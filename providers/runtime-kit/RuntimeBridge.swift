#if DEBUG
import Foundation

@MainActor
final class RuntimeBridge {
    private static let requestLimit = 16_384
    private let request: URL
    private let response: URL
    private weak var runtime: RuntimeKit?
    private var completed = Set<String>()
    private var pendingResponse: (id: String, data: Data)?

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
        RunLoop.main.add(timer, forMode: .common)
        poll()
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
        guard let id = raw as? String, id.utf8.count == 32,
              id.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return nil }
        return id
    }

    private static func readObject(_ url: URL) -> [String: Any]? {
        guard let file = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? file.close() }
        guard let data = try? file.read(upToCount: requestLimit + 1), data.count <= requestLimit else { return nil }
        return decode(data)
    }

    private static func decode(_ data: Data) -> [String: Any]? {
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    private static func encode(_ object: [String: Any]) throws -> Data {
        try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    }
}
#endif
