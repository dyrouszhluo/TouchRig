import Foundation

private func fail(_ message: String, line: UInt = #line) -> Never {
    fputs("FAIL (line \(line)): \(message)\n", stderr)
    exit(1)
}

private func expect(_ condition: @autoclosure () -> Bool, _ message: String, line: UInt = #line) {
    if !condition() {
        fail(message, line: line)
    }
}

private func hexID(_ n: Int) -> String {
    String(format: "%032x", n)
}

private func writeJSON(_ object: Any, to url: URL) throws {
    let data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    let tmp = url.deletingLastPathComponent().appendingPathComponent(".\(url.lastPathComponent).tmp")
    try data.write(to: tmp, options: .atomic)
    if FileManager.default.fileExists(atPath: url.path) {
        _ = try FileManager.default.replaceItemAt(url, withItemAt: tmp)
    } else {
        try FileManager.default.moveItem(at: tmp, to: url)
    }
}

private func readResponse(from dir: URL) throws -> AppLoopGATTResponse {
    let data = try Data(contentsOf: dir.appendingPathComponent("response.json"))
    return try JSONDecoder().decode(AppLoopGATTResponse.self, from: data)
}

@MainActor
private func runTests() throws {
    let fm = FileManager.default
    let tempDir = fm.temporaryDirectory.appendingPathComponent("apploop-gatt-test-\(UUID().uuidString)", isDirectory: true)
    defer { try? fm.removeItem(at: tempDir) }

    // 1. Env gating: APPLOOP_GATT must be "1"
    AppLoopGATT.resetForTesting()
    expect(!AppLoopGATT.startForTesting(directory: tempDir, environment: [:]), "should not start without env")
    expect(!AppLoopGATT.startForTesting(directory: tempDir, environment: ["APPLOOP_GATT": "0"]), "should not start with 0")
    expect(!fm.fileExists(atPath: tempDir.appendingPathComponent("ready.json").path), "ready.json must not exist when disabled")

    // 2. Start with APPLOOP_GATT=1 writes ready.json {"version":1}
    expect(AppLoopGATT.startForTesting(directory: tempDir, environment: ["APPLOOP_GATT": "1"]), "should start with APPLOOP_GATT=1")
    let readyData = try Data(contentsOf: tempDir.appendingPathComponent("ready.json"))
    let readyObj = try JSONSerialization.jsonObject(with: readyData) as? [String: Any]
    expect((readyObj?["version"] as? Int) == 1, "ready.json must have version 1")

    var observedEvents: [AppLoopGATTEvent] = []
    let token = AppLoopGATT.addObserver { _, event in
        if let event = event {
            observedEvents.append(event)
        }
    }
    defer { AppLoopGATT.removeObserver(token) }

    let reqURL = tempDir.appendingPathComponent("request.json")

    func send(_ id: String, action: String, params: [String: Any]? = nil) throws -> AppLoopGATTResponse {
        var payload: [String: Any] = ["id": id, "action": action]
        if let params = params {
            payload["params"] = params
        }
        try writeJSON(payload, to: reqURL)
        AppLoopGATT.pollOnceForTesting()
        return try readResponse(from: tempDir)
    }

    // 3. Initial inspect
    var resp = try send(hexID(1), action: "inspect", params: [:])
    expect(resp.ok && resp.id == hexID(1), "inspect should succeed")
    expect(resp.snapshot?.state == "idle", "initial state should be idle")
    expect(resp.snapshot?.characteristics["2A37"]?.value == 72, "default heart_rate should be 72")
    expect(resp.snapshot?.characteristics["FFF1"]?.value == 0, "default echo should be 0")

    // 4. Bad state denials from idle
    resp = try send(hexID(2), action: "scan")
    expect(!resp.ok && resp.error?.code == "invalid_state", "scan from idle must fail")
    resp = try send(hexID(3), action: "connect")
    expect(!resp.ok && resp.error?.code == "invalid_state", "connect from idle must fail")
    resp = try send(hexID(4), action: "read", params: ["characteristic": "2A37"])
    expect(!resp.ok && resp.error?.code == "invalid_state", "read from idle must fail")
    resp = try send(hexID(5), action: "disconnect")
    expect(!resp.ok && resp.error?.code == "invalid_state", "disconnect from idle must fail")

    // 5. Advertise -> Scan -> Connect
    resp = try send(hexID(6), action: "advertise")
    expect(resp.ok && resp.snapshot?.state == "advertising", "advertise should transition to advertising")

    resp = try send(hexID(7), action: "connect")
    expect(!resp.ok && resp.error?.code == "invalid_state", "connect before scan must fail")

    resp = try send(hexID(8), action: "scan")
    expect(resp.ok && resp.snapshot?.state == "scanned", "scan should transition to scanned")

    resp = try send(hexID(9), action: "connect")
    expect(resp.ok && resp.snapshot?.state == "connected", "connect should transition to connected")

    // 6. Read / Write / Subscribe / Notify
    resp = try send(hexID(10), action: "read", params: ["characteristic": "2A37"])
    expect(resp.ok && resp.snapshot?.characteristics["2A37"]?.value == 72, "read 2A37 should succeed")

    resp = try send(hexID(11), action: "write", params: ["characteristic": "2A37", "value": 80])
    expect(!resp.ok && resp.error?.code == "not_writable", "write to 2A37 must fail with not_writable")

    resp = try send(hexID(12), action: "write", params: ["characteristic": "FFF1", "value": 42])
    expect(resp.ok && resp.snapshot?.characteristics["FFF1"]?.value == 42, "write FFF1 should update value to 42")

    resp = try send(hexID(13), action: "notify", params: ["characteristic": "2A37", "value": 88])
    expect(!resp.ok && resp.error?.code == "not_subscribed", "notify before subscribe must fail")

    resp = try send(hexID(14), action: "subscribe", params: ["characteristic": "2A37"])
    expect(resp.ok && resp.snapshot?.characteristics["2A37"]?.subscribed == true, "subscribe 2A37 should succeed")

    resp = try send(hexID(15), action: "subscribe", params: ["characteristic": "2A37"])
    expect(!resp.ok && resp.error?.code == "invalid_state", "duplicate subscribe must fail")

    resp = try send(hexID(16), action: "notify", params: ["characteristic": "2A37", "value": 88])
    expect(resp.ok && resp.snapshot?.characteristics["2A37"]?.value == 88, "notify 2A37 should update value to 88")

    // 7. Duplicate request ID protection
    let eventsBeforeDup = resp.snapshot?.events.count ?? 0
    AppLoopGATT.pollOnceForTesting()
    resp = try readResponse(from: tempDir)
    expect((resp.snapshot?.events.count ?? -1) == eventsBeforeDup, "re-polling same request.json must not duplicate execution")

    // Write a different action with already-processed ID -> must return cached response without executing
    try writeJSON(["id": hexID(16), "action": "disconnect"], to: reqURL)
    AppLoopGATT.pollOnceForTesting()
    resp = try readResponse(from: tempDir)
    expect(resp.ok && resp.snapshot?.state == "connected", "reusing processed ID must not execute new action")

    // 8. Validation errors (bad ID, bad action, bad params, bool/float/range)
    resp = try send("BAD_ID", action: "inspect")
    expect(!resp.ok && resp.error?.code == "invalid_request", "invalid hex ID must fail")

    resp = try send(hexID(17), action: "bogus")
    expect(!resp.ok && resp.error?.code == "invalid_action", "unknown action must fail")

    resp = try send(hexID(18), action: "write", params: ["characteristic": "FFF1", "value": 256])
    expect(!resp.ok && resp.error?.code == "invalid_params", "value > 255 must fail")

    resp = try send(hexID(19), action: "write", params: ["characteristic": "FFF1", "value": -1])
    expect(!resp.ok && resp.error?.code == "invalid_params", "value < 0 must fail")

    resp = try send(hexID(20), action: "write", params: ["characteristic": "FFF1", "value": true])
    expect(!resp.ok && resp.error?.code == "invalid_params", "bool value must fail")

    resp = try send(hexID(21), action: "read", params: ["characteristic": "DEAD"])
    expect(!resp.ok && resp.error?.code == "unknown_characteristic", "unknown characteristic must fail")

    // 9. Disconnect clears subscriptions
    resp = try send(hexID(22), action: "disconnect")
    expect(resp.ok && resp.snapshot?.state == "idle", "disconnect should transition to idle")
    expect(resp.snapshot?.characteristics["2A37"]?.subscribed == false, "disconnect must clear subscriptions")

    // 10. Bounded events (max 32)
    resp = try send(hexID(23), action: "advertise")
    expect(resp.ok, "advertise should succeed")
    resp = try send(hexID(24), action: "scan")
    expect(resp.ok, "scan should succeed")
    resp = try send(hexID(25), action: "connect")
    expect(resp.ok, "connect should succeed")
    for i in 0..<40 {
        resp = try send(hexID(100 + i), action: "write", params: ["characteristic": "FFF1", "value": i % 256])
        expect(resp.ok, "write \(i) should succeed")
    }
    expect((resp.snapshot?.events.count ?? 0) == AppLoopGATTPeripheral.maxEvents, "events must be capped at 32")

    // 11. Reset returns to idle and defaults
    resp = try send(hexID(200), action: "reset")
    expect(resp.ok && resp.snapshot?.state == "idle", "reset should return to idle")
    expect(resp.snapshot?.characteristics["2A37"]?.value == 72, "reset should restore 2A37 default")
    expect(resp.snapshot?.characteristics["FFF1"]?.value == 0, "reset should restore FFF1 default")

    // 12. Observer received events
    expect(!observedEvents.isEmpty, "observer should have received events")

    print("AppLoopGATT macOS self-tests passed.")
}

do {
    try MainActor.assumeIsolated {
        try runTests()
    }
} catch {
    fputs("FAIL: unexpected error\n", stderr)
    exit(1)
}
