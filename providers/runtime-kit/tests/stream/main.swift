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
    _ = runtime.response(for: "profile")
    runtime.log("profile.fetched")
}
runtime.registerAction("stop") { _ in
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { runtime.stop() }
}
runtime.registerEndpoint("profile", successBody: Data("fixture".utf8))
runtime.registerLog("profile.fetched")
runtime.registerReset { count = 0 }

let enabled = try runtime.startIfEnabled()
precondition(enabled)
RunLoop.main.run(until: Date().addingTimeInterval(45))
