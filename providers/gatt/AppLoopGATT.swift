import Foundation

#if (DEBUG && targetEnvironment(simulator)) || APPLOOP_GATT_HOST_TEST

public enum AppLoopGATTState: String, Codable, Equatable, Sendable {
    case idle
    case advertising
    case scanned
    case connected
}

public struct AppLoopGATTCharacteristicSnapshot: Codable, Equatable, Sendable {
    public let name: String
    public let properties: [String]
    public let subscribed: Bool
    public let value: Int
}

public struct AppLoopGATTEvent: Codable, Equatable, Sendable {
    public let seq: Int
    public let action: String
    public let state: String
    public let characteristic: String?
    public let value: Int?
}

public struct AppLoopGATTSnapshot: Codable, Equatable, Sendable {
    public let state: String
    public let characteristics: [String: AppLoopGATTCharacteristicSnapshot]
    public let events: [AppLoopGATTEvent]
}

public struct AppLoopGATTError: Codable, Equatable, Sendable {
    public let code: String
}

public struct AppLoopGATTResponse: Codable, Equatable, Sendable {
    public let id: String
    public let ok: Bool
    public let snapshot: AppLoopGATTSnapshot?
    public let error: AppLoopGATTError?
}

public typealias AppLoopGATTObserver = @MainActor (AppLoopGATTSnapshot, AppLoopGATTEvent?) -> Void

private struct CharacteristicState {
    let name: String
    let properties: [String]
    var subscribed: Bool
    var value: Int
}

private enum Action: String {
    case inspect
    case advertise
    case scan
    case connect
    case read
    case write
    case subscribe
    case notify
    case disconnect
    case reset
}

private struct ParsedRequest {
    let id: String
    let action: Action
    let characteristic: String?
    let value: Int?
}

@MainActor
public final class AppLoopGATTPeripheral {
    public static let maxEvents = 32
    private static let maxProcessedIDs = 256
    private static let validCharacteristics: Set<String> = ["2A37", "FFF1"]

    private var state: AppLoopGATTState = .idle
    private var characteristics: [String: CharacteristicState] = AppLoopGATTPeripheral.defaultCharacteristics()
    private var events: [AppLoopGATTEvent] = []
    private var nextSeq: Int = 1
    private var processedOrder: [String] = []
    private var processedResponses: [String: AppLoopGATTResponse] = [:]
    private var observers: [UUID: AppLoopGATTObserver] = [:]

    public init() {}

    private static func defaultCharacteristics() -> [String: CharacteristicState] {
        [
            "2A37": CharacteristicState(
                name: "heart_rate",
                properties: ["read", "notify"],
                subscribed: false,
                value: 72
            ),
            "FFF1": CharacteristicState(
                name: "echo",
                properties: ["read", "write", "notify"],
                subscribed: false,
                value: 0
            ),
        ]
    }

    @discardableResult
    public func addObserver(_ observer: @escaping AppLoopGATTObserver) -> UUID {
        let token = UUID()
        observers[token] = observer
        return token
    }

    public func removeObserver(_ token: UUID) {
        observers.removeValue(forKey: token)
    }

    public func snapshot() -> AppLoopGATTSnapshot {
        var charSnapshots: [String: AppLoopGATTCharacteristicSnapshot] = [:]
        for (uuid, item) in characteristics {
            charSnapshots[uuid] = AppLoopGATTCharacteristicSnapshot(
                name: item.name,
                properties: item.properties,
                subscribed: item.subscribed,
                value: item.value
            )
        }
        return AppLoopGATTSnapshot(
            state: state.rawValue,
            characteristics: charSnapshots,
            events: events
        )
    }

    public func hasProcessed(requestID: String) -> Bool {
        processedResponses[requestID] != nil
    }

    public func resetAll() {
        state = .idle
        characteristics = Self.defaultCharacteristics()
        events = []
        nextSeq = 1
        processedOrder = []
        processedResponses = [:]
    }

    public func handleRequestData(_ data: Data) -> AppLoopGATTResponse {
        guard let rawObject = try? JSONSerialization.jsonObject(with: data, options: []),
              let dict = rawObject as? [String: Any] else {
            return errorResponse(id: "", code: "invalid_request")
        }

        let rawID = dict["id"] as? String ?? ""
        guard Self.isValidHexID(rawID) else {
            return errorResponse(id: "", code: "invalid_request")
        }

        if let cached = processedResponses[rawID] {
            return cached
        }

        let response: AppLoopGATTResponse
        switch parseRequest(id: rawID, dict: dict) {
        case .failure(let code):
            response = errorResponse(id: rawID, code: code)
        case .success(let req):
            response = execute(req)
        }

        recordProcessed(id: rawID, response: response)
        return response
    }

    private func execute(_ req: ParsedRequest) -> AppLoopGATTResponse {
        switch req.action {
        case .inspect:
            return okResponse(id: req.id)

        case .reset:
            state = .idle
            characteristics = Self.defaultCharacteristics()
            let event = appendEvent(action: req.action.rawValue, characteristic: nil, value: nil)
            notifyObservers(event: event)
            return okResponse(id: req.id)

        case .advertise:
            guard state == .idle else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            state = .advertising
            let event = appendEvent(action: req.action.rawValue, characteristic: nil, value: nil)
            notifyObservers(event: event)
            return okResponse(id: req.id)

        case .scan:
            guard state == .advertising else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            state = .scanned
            let event = appendEvent(action: req.action.rawValue, characteristic: nil, value: nil)
            notifyObservers(event: event)
            return okResponse(id: req.id)

        case .connect:
            guard state == .scanned else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            state = .connected
            let event = appendEvent(action: req.action.rawValue, characteristic: nil, value: nil)
            notifyObservers(event: event)
            return okResponse(id: req.id)

        case .disconnect:
            guard state == .connected else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            state = .idle
            for key in characteristics.keys {
                characteristics[key]?.subscribed = false
            }
            let event = appendEvent(action: req.action.rawValue, characteristic: nil, value: nil)
            notifyObservers(event: event)
            return okResponse(id: req.id)

        case .read:
            guard state == .connected else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            guard let charID = req.characteristic, let charState = characteristics[charID] else {
                return errorResponse(id: req.id, code: "unknown_characteristic")
            }
            let event = appendEvent(action: req.action.rawValue, characteristic: charID, value: charState.value)
            notifyObservers(event: event)
            return okResponse(id: req.id)

        case .write:
            guard state == .connected else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            guard let charID = req.characteristic, var charState = characteristics[charID] else {
                return errorResponse(id: req.id, code: "unknown_characteristic")
            }
            guard charState.properties.contains("write") else {
                return errorResponse(id: req.id, code: "not_writable")
            }
            guard let value = req.value else {
                return errorResponse(id: req.id, code: "invalid_params")
            }
            charState.value = value
            characteristics[charID] = charState
            let event = appendEvent(action: req.action.rawValue, characteristic: charID, value: value)
            notifyObservers(event: event)
            return okResponse(id: req.id)

        case .subscribe:
            guard state == .connected else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            guard let charID = req.characteristic, var charState = characteristics[charID] else {
                return errorResponse(id: req.id, code: "unknown_characteristic")
            }
            guard !charState.subscribed else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            charState.subscribed = true
            characteristics[charID] = charState
            let event = appendEvent(action: req.action.rawValue, characteristic: charID, value: nil)
            notifyObservers(event: event)
            return okResponse(id: req.id)

        case .notify:
            guard state == .connected else {
                return errorResponse(id: req.id, code: "invalid_state")
            }
            guard let charID = req.characteristic, var charState = characteristics[charID] else {
                return errorResponse(id: req.id, code: "unknown_characteristic")
            }
            guard charState.subscribed else {
                return errorResponse(id: req.id, code: "not_subscribed")
            }
            if let value = req.value {
                charState.value = value
                characteristics[charID] = charState
            }
            let event = appendEvent(action: req.action.rawValue, characteristic: charID, value: charState.value)
            notifyObservers(event: event)
            return okResponse(id: req.id)
        }
    }

    private enum ParseResult {
        case success(ParsedRequest)
        case failure(String)
    }

    private func parseRequest(id: String, dict: [String: Any]) -> ParseResult {
        let allowedTopKeys: Set<String> = ["id", "action", "params"]
        for key in dict.keys where !allowedTopKeys.contains(key) {
            return .failure("invalid_request")
        }

        guard let actionName = dict["action"] as? String,
              let action = Action(rawValue: actionName) else {
            return .failure("invalid_action")
        }

        var paramsDict: [String: Any] = [:]
        if let rawParams = dict["params"] {
            guard let castParams = rawParams as? [String: Any] else {
                return .failure("invalid_params")
            }
            paramsDict = castParams
        }

        let allowedParamKeys: Set<String> = ["characteristic", "value"]
        for key in paramsDict.keys where !allowedParamKeys.contains(key) {
            return .failure("invalid_params")
        }

        var characteristic: String? = nil
        if let rawChar = paramsDict["characteristic"] {
            guard let charStr = rawChar as? String else {
                return .failure("invalid_params")
            }
            guard Self.validCharacteristics.contains(charStr) else {
                return .failure("unknown_characteristic")
            }
            characteristic = charStr
        }

        var intValue: Int? = nil
        if let rawValue = paramsDict["value"] {
            guard let parsedInt = Self.strictByteInt(rawValue) else {
                return .failure("invalid_params")
            }
            intValue = parsedInt
        }

        switch action {
        case .inspect, .advertise, .scan, .connect, .disconnect, .reset:
            if characteristic != nil || intValue != nil {
                return .failure("invalid_params")
            }
        case .read, .subscribe:
            if characteristic == nil || intValue != nil {
                return .failure("invalid_params")
            }
        case .write:
            if characteristic == nil || intValue == nil {
                return .failure("invalid_params")
            }
        case .notify:
            if characteristic == nil {
                return .failure("invalid_params")
            }
        }

        return .success(ParsedRequest(id: id, action: action, characteristic: characteristic, value: intValue))
    }

    private func appendEvent(action: String, characteristic: String?, value: Int?) -> AppLoopGATTEvent {
        let event = AppLoopGATTEvent(
            seq: nextSeq,
            action: action,
            state: state.rawValue,
            characteristic: characteristic,
            value: value
        )
        nextSeq += 1
        events.append(event)
        if events.count > Self.maxEvents {
            events.removeFirst(events.count - Self.maxEvents)
        }
        return event
    }

    private func notifyObservers(event: AppLoopGATTEvent?) {
        let current = snapshot()
        for observer in observers.values {
            observer(current, event)
        }
    }

    private func okResponse(id: String) -> AppLoopGATTResponse {
        AppLoopGATTResponse(id: id, ok: true, snapshot: snapshot(), error: nil)
    }

    private func errorResponse(id: String, code: String) -> AppLoopGATTResponse {
        AppLoopGATTResponse(id: id, ok: false, snapshot: nil, error: AppLoopGATTError(code: code))
    }

    private func recordProcessed(id: String, response: AppLoopGATTResponse) {
        if processedResponses[id] == nil {
            processedOrder.append(id)
        }
        processedResponses[id] = response
        while processedOrder.count > Self.maxProcessedIDs {
            let evicted = processedOrder.removeFirst()
            processedResponses.removeValue(forKey: evicted)
        }
    }

    private static func isValidHexID(_ id: String) -> Bool {
        guard id.utf8.count == 32 else { return false }
        for byte in id.utf8 {
            let isDigit = byte >= 48 && byte <= 57
            let isLowerHex = byte >= 97 && byte <= 102
            if !isDigit && !isLowerHex {
                return false
            }
        }
        return true
    }

    private static func strictByteInt(_ raw: Any) -> Int? {
        guard let number = raw as? NSNumber else { return nil }
        if CFGetTypeID(number) == CFBooleanGetTypeID() {
            return nil
        }
        let doubleValue = number.doubleValue
        guard doubleValue.isFinite, doubleValue.rounded() == doubleValue else {
            return nil
        }
        let intValue = Int(doubleValue)
        guard intValue >= 0 && intValue <= 255 else {
            return nil
        }
        return intValue
    }
}

@MainActor
public enum AppLoopGATT {
    public static let shared = AppLoopGATTPeripheral()

    private static var timer: Timer?
    private static var baseDirectory: URL?
    private static var lastObservedData: Data?
    private static var started = false

    public static func start() {
        guard ProcessInfo.processInfo.environment["APPLOOP_GATT"] == "1" else {
            return
        }
        guard !started else { return }
        guard let docs = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).first else {
            return
        }
        let dir = docs.appendingPathComponent("AppLoopGATT", isDirectory: true)
        startInternal(directory: dir, scheduleTimer: true)
    }

    public static func stop() {
        timer?.invalidate()
        timer = nil
        started = false
        baseDirectory = nil
        lastObservedData = nil
    }

    @discardableResult
    public static func addObserver(_ observer: @escaping AppLoopGATTObserver) -> UUID {
        shared.addObserver(observer)
    }

    public static func removeObserver(_ token: UUID) {
        shared.removeObserver(token)
    }

    private static func startInternal(directory: URL, scheduleTimer: Bool) {
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            let readyData = Data("{\"version\":1}\n".utf8)
            try writeAtomically(data: readyData, to: directory.appendingPathComponent("ready.json"))
        } catch {
            return
        }

        baseDirectory = directory
        started = true
        lastObservedData = nil

        if scheduleTimer {
            let pollTimer = Timer(timeInterval: 0.05, repeats: true) { _ in
                Task { @MainActor in
                    AppLoopGATT.pollOnce()
                }
            }
            RunLoop.main.add(pollTimer, forMode: .common)
            timer = pollTimer
        }
    }

    private static func pollOnce() {
        guard started, let dir = baseDirectory else { return }
        let reqURL = dir.appendingPathComponent("request.json")
        guard FileManager.default.fileExists(atPath: reqURL.path),
              let data = try? Data(contentsOf: reqURL),
              !data.isEmpty else {
            return
        }
        if let last = lastObservedData, last == data {
            return
        }
        lastObservedData = data

        let response = shared.handleRequestData(data)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        guard let encoded = try? encoder.encode(response) else {
            return
        }
        let respURL = dir.appendingPathComponent("response.json")
        try? writeAtomically(data: encoded, to: respURL)
    }

    private static func writeAtomically(data: Data, to destination: URL) throws {
        let tmp = destination.deletingLastPathComponent()
            .appendingPathComponent(".\(destination.lastPathComponent).\(UUID().uuidString).tmp")
        try data.write(to: tmp, options: .atomic)
        let fm = FileManager.default
        if fm.fileExists(atPath: destination.path) {
            _ = try fm.replaceItemAt(destination, withItemAt: tmp)
        } else {
            try fm.moveItem(at: tmp, to: destination)
        }
    }

    #if APPLOOP_GATT_HOST_TEST
    @discardableResult
    public static func startForTesting(directory: URL, environment: [String: String]) -> Bool {
        guard environment["APPLOOP_GATT"] == "1" else {
            return false
        }
        guard !started else { return true }
        startInternal(directory: directory, scheduleTimer: false)
        return started
    }

    public static func pollOnceForTesting() {
        pollOnce()
    }

    public static func resetForTesting() {
        stop()
        shared.resetAll()
    }
    #endif
}

#else

import Foundation

public enum AppLoopGATT {
    public static func start() {}
}

#endif
