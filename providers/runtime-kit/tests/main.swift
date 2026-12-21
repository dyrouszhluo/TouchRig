import Foundation

private struct SimulatedFailure: Error, CustomStringConvertible {
    var description: String { "test-secret-throw" }
}

private let directory = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
private let requestURL = directory.appendingPathComponent("request.json")
private let responseURL = directory.appendingPathComponent("response.json")
private let runtime = RuntimeKit()
private var login = RuntimeLoginStatus.signedIn
private var alias = "demo-a"
private var route = "home"
private var count = 0
private var attempts = 0

let enabled = try runtime.startIfEnabled()
precondition(!enabled)

runtime.observeLogin(aliases: ["demo-a", "demo-b"]) { (login, alias) }
runtime.observeRoute(identifiers: ["home", "detail"]) { route }
runtime.observeStorage("count", as: .integer) { .integer(count) }
runtime.observeStorage("preference", as: .symbol(["compact"])) { .symbol("unsafe-unregistered-value") }
runtime.registerLog("state.changed", fields: ["status": .symbol(["active"]), "attempts": .integer, "token": .redacted])
runtime.registerEndpoint("profile", successBody: Data("fixture".utf8), failureBody: Data("broken".utf8))
runtime.registerAction("select", arguments: ["alias": ["demo-a", "demo-b"]]) {
    attempts += 1
    count += 1
    alias = $0["alias"]!
    precondition(runtime.captureTrace() == nil)
    runtime.log("state.changed")
}
runtime.registerAction("fail") { _ in throw SimulatedFailure() }
runtime.registerReset {
    login = .signedOut
    route = "home"
    count = 0
}

func json(_ object: [String: Any]) throws -> Data {
    try JSONSerialization.data(withJSONObject: object, options: .sortedKeys)
}

func read(_ url: URL) throws -> [String: Any] {
    try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as! [String: Any]
}

func id(_ number: Int) -> String { String(format: "%032x", number) }

func send(_ number: Int, _ action: String, _ params: [String: Any] = [:]) throws {
    try json(["id": id(number), "action": action, "params": params]).write(to: requestURL, options: .atomic)
}

private let bridge = try RuntimeBridge(directory: directory, runtime: runtime)

@MainActor
func execute(_ number: Int, _ action: String, _ params: [String: Any] = [:]) throws -> [String: Any] {
    try send(number, action, params)
    bridge.poll()
    let response = try read(responseURL)
    precondition(response["id"] as? String == id(number))
    return response
}

func snapshot(_ response: [String: Any]) -> [String: Any] {
    precondition(response["ok"] as? Bool == true)
    return response["snapshot"] as! [String: Any]
}

func network(_ response: [String: Any]) -> [String: Any] {
    (snapshot(response)["network"] as! [String: [String: Any]])["profile"]!
}

func checkError(_ code: String, _ response: [String: Any]) {
    precondition(response["ok"] as? Bool == false && response["snapshot"] == nil)
    precondition((response["error"] as? [String: String])?["code"] == code)
}

let ready = try read(directory.appendingPathComponent("ready.json"))
precondition(ready["version"] as? Int == 1)

runtime.log("unknown-event-test-secret")
runtime.log("state.changed", fields: [
    "status": .symbol("active"), "attempts": .integer(1), "token": .symbol("test-secret-token"),
    "test-secret-field": .boolean(true)
])
runtime.log("state.changed", level: .warning, fields: ["status": .symbol("test-secret-wrong-symbol")])
let initial = snapshot(try execute(1, "inspect"))
let initialBytes = try Data(contentsOf: responseURL)
precondition(!String(decoding: initialBytes, as: UTF8.self).contains("test-secret"))
let logs = initial["logs"] as! [[String: Any]]
let firstFields = logs[0]["fields"] as! [String: Any]
precondition(logs.count == 2 && firstFields["status"] as? String == "active")
precondition(firstFields["attempts"] as? Int == 1 && firstFields["token"] as? String == "[REDACTED]")
precondition((logs[1]["fields"] as! [String: String])["status"] == "[REDACTED]")
precondition((initial["login"] as! [String: Any])["alias"] as? String == "demo-a")
precondition((initial["storage"] as! [String: Any])["preference"] == nil)
precondition(initial["actions"] as? [String] == ["fail", "select"])

alias = "test-secret-account"
route = "test-secret-route"
let hidden = snapshot(try execute(2, "inspect"))
precondition((hidden["login"] as! [String: Any])["alias"] is NSNull)
precondition(hidden["route"] is NSNull)

let selected = try execute(3, "perform", ["name": "select", "args": ["alias": "demo-b"]])
precondition(snapshot(selected)["storage"] as? [String: Int] == ["count": 1])
let fileLogs = snapshot(selected)["logs"] as! [[String: Any]]
precondition(fileLogs.count == 3 && fileLogs.allSatisfy { $0["traceId"] == nil })
bridge.poll()
try send(1, "perform", ["name": "select", "args": ["alias": "demo-a"]])
bridge.poll()
let stillSelected = try read(responseURL)
precondition(stillSelected["id"] as? String == id(3) && attempts == 1 && alias == "demo-b")

checkError("INVALID_ARGUMENTS", try execute(4, "perform", ["name": "select", "args": ["alias": true]]))
checkError("INVALID_ARGUMENTS", try execute(5, "perform", ["name": "select", "args": ["alias": "not-registered"]]))
checkError("UNKNOWN_ACTION", try execute(6, "perform", ["name": "unregistered"]))
checkError("ACTION_FAILED", try execute(7, "perform", ["name": "fail"]))
let failure = try Data(contentsOf: responseURL)
precondition(!String(decoding: failure, as: UTF8.self).contains("test-secret"))
checkError("UNKNOWN_ACTION", try execute(8, "unrecognized"))
checkError("UNKNOWN_ENDPOINT", try execute(9, "mock", ["endpoint": "https://example.invalid", "outcome": "success"]))
checkError("INVALID_ARGUMENTS", try execute(10, "mock", ["endpoint": "profile", "outcome": "arbitrary"]))
precondition(attempts == 1)

if case .denied = runtime.response(for: "profile") {} else { preconditionFailure("expected deny on miss") }
if case .denied = runtime.response(for: "unregistered") {} else { preconditionFailure("expected deny for unknown endpoint") }
let miss = network(try execute(11, "inspect"))
precondition(miss["misses"] as? Int == 1 && miss["hits"] as? Int == 0)
_ = try execute(12, "mock", ["endpoint": "profile", "outcome": "success"])
if case .response(200, let data) = runtime.response(for: "profile") {
    precondition(data == Data("fixture".utf8))
} else { preconditionFailure("expected HTTP 200") }
_ = try execute(13, "mock", ["endpoint": "profile", "outcome": "http-500"])
if case .response(500, let data) = runtime.response(for: "profile") {
    precondition(data == Data("broken".utf8))
} else { preconditionFailure("expected HTTP 500") }
_ = try execute(14, "mock", ["endpoint": "profile", "outcome": "timeout"])
if case .timeout = runtime.response(for: "profile") {} else { preconditionFailure("expected timeout") }
let cleared = network(try execute(15, "mock", ["endpoint": "profile", "outcome": "clear"]))
precondition(cleared["hits"] as? Int == 3 && cleared["misses"] as? Int == 1 && cleared["outcome"] is NSNull)
let reset = try execute(16, "reset")
precondition(network(reset)["hits"] as? Int == 0 && network(reset)["misses"] as? Int == 0)
precondition((snapshot(reset)["logs"] as! [[String: Any]]).isEmpty && count == 0)
precondition((snapshot(reset)["login"] as! [String: Any])["alias"] is NSNull)

try json(["id": id(17), "action": "inspect", "params": [1]]).write(to: requestURL, options: .atomic)
bridge.poll()
checkError("INVALID_REQUEST", try read(responseURL))
try Data(#"{"id":"INVALID","action":"reset","params":{}}"#.utf8).write(to: requestURL, options: .atomic)
bridge.poll()
let lastResponse = try read(responseURL)
precondition(lastResponse["id"] as? String == id(17))
try Data("{".utf8).write(to: requestURL, options: .atomic)
bridge.poll()
let afterTruncated = try read(responseURL)
precondition(afterTruncated["id"] as? String == id(17))

try FileManager.default.removeItem(at: responseURL)
try FileManager.default.createDirectory(at: responseURL, withIntermediateDirectories: false)
try Data("blocked".utf8).write(to: responseURL.appendingPathComponent("marker"))
try send(18, "perform", ["name": "select", "args": ["alias": "demo-a"]])
bridge.poll()
bridge.poll()
precondition(attempts == 2)
try FileManager.default.removeItem(at: responseURL)
bridge.poll()
let recovered = try read(responseURL)
precondition(recovered["id"] as? String == id(18) && attempts == 2)
let restarted = try RuntimeBridge(directory: directory, runtime: runtime)
restarted.poll()
precondition(attempts == 2)
bridge.start()
try send(19, "inspect")
let deadline = Date().addingTimeInterval(2)
while (try read(responseURL))["id"] as? String != id(19) && Date() < deadline {
    RunLoop.main.run(until: Date().addingTimeInterval(0.05))
}
let polled = try read(responseURL)
precondition(polled["id"] as? String == id(19))
print("RuntimeKit tests passed")
