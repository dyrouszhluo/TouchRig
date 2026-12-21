import Foundation

let runtime = RuntimeKit()
var count = 0
var mutations = 0
runtime.observeStorage("count", as: .integer) { .integer(count) }
runtime.observeStorage("mutations", as: .integer) { .integer(mutations) }
runtime.registerAction("burst") { _ in
    for value in 1...3 {
        count = value
        runtime.publish()
    }
}
runtime.registerAction("stall") { _ in
    mutations += 1
    Thread.sleep(forTimeInterval: 4)
}
runtime.registerAction("fetch") { _ in
    let observation = runtime.beginNetwork("profile")
    guard case .response(let status, _) = runtime.response(for: "profile") else {
        preconditionFailure("Expected a configured mock")
    }
    runtime.log("profile.fetched")
    let trace = runtime.captureTrace()
    DispatchQueue.main.async {
        precondition(runtime.captureTrace() == nil)
        runtime.log("callback.unbound")
        runtime.withTrace(trace) {
            runtime.recordStorage("count", .saveSucceeded)
            runtime.recordStorage("count", .saveFailed)
            runtime.recordStorage("count", .readback(matched: false))
            runtime.recordStorage("https://fixture.invalid/private", .saveFailed)
        }
        runtime.finishNetwork(observation, completion: .httpStatus(status), retries: 111, mockMatched: true)
        runtime.finishNetwork(observation, completion: .cancelled, mockMatched: false)
        precondition(runtime.beginNetwork("https://fixture.invalid/private") == nil)
        runtime.log("callback.done")
    }
}
runtime.registerAction("stop") { _ in
    runtime.log("callback.done")
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { runtime.stop() }
}
runtime.registerEndpoint("profile", successBody: Data("private fixture body".utf8))
runtime.registerLog("profile.fetched")
runtime.registerLog("callback.unbound")
runtime.registerLog("callback.done")
runtime.registerReset { count = 0 }

let enabled = try runtime.startIfEnabled()
precondition(enabled)
RunLoop.main.run(until: Date().addingTimeInterval(45))
