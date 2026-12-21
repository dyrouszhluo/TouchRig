package dev.apploop.runtime

/**
 * Standalone JVM test runner using Kotlin check() with no JUnit or third-party dependencies.
 */
fun main() {
    testInspectAndActions()
    testMockNetworkAndReset()
    testBoundedRedactedLogs()
    testEnvelopeValidation()
    testActionTraceAndTypedObservations()
    testRuntimeStream()
    println("RuntimeKitTestMain: all checks passed.")
}

private fun testActionTraceAndTypedObservations() {
    val kit = RuntimeKit()
    val other = RuntimeKit()
    kit.registerLog("action.ran")
    kit.registerEndpoint("profile", "private fixture body".encodeToByteArray())
    kit.observeStorage("counter", RuntimeField.IntField) { RuntimeValue.IntValue(0) }
    var captured: RuntimeKit.TraceContext? = null
    lateinit var observation: RuntimeKit.NetworkObservation
    kit.registerAction("trace") {
        captured = kit.captureTrace()
        observation = checkNotNull(kit.beginNetwork("profile"))
        kit.log("action.ran")
        error("private failure text")
    }
    kit.registerAction("finish") {
        kit.withTrace(captured) {
            kit.recordStorage("counter", RuntimeStorageObservation.SaveSucceeded)
            kit.recordStorage("counter", RuntimeStorageObservation.SaveFailed)
            kit.recordStorage("counter", RuntimeStorageObservation.Readback(matched = true))
            kit.recordStorage("private/path", RuntimeStorageObservation.SaveFailed)
        }
        kit.log("action.ran")
    }
    fun request(id: String, name: String) = mapOf("id" to id, "action" to "perform", "params" to mapOf("name" to name))
    fun logRows() = (kit.snapshot()["logs"] as List<*>).filterIsInstance<Map<*, *>>()

    val first = "a".repeat(32)
    val second = "b".repeat(32)
    val third = "c".repeat(32)
    check(kit.handleEnvelope(request(first, "trace"))?.get("ok") == false)
    check(captured == null && logRows().all { "traceId" !in it })

    val failed = kit.handleAuthenticatedStreamEnvelope(request(second, "trace"))
    check(failed?.get("ok") == false && "private" !in failed.toString())
    check(kit.captureTrace() == null && captured != null)
    other.withTrace(captured) { check(other.captureTrace() == null) }
    other.finishNetwork(observation, RuntimeNetworkCompletion.TransportFailure, mockMatched = false)
    check(kit.handleAuthenticatedStreamEnvelope(request(third, "finish"))?.get("ok") == true)
    check(kit.captureTrace() == null)
    kit.finishNetwork(observation, RuntimeNetworkCompletion.Cancelled, retries = -1, mockMatched = false)
    kit.finishNetwork(observation, RuntimeNetworkCompletion.HttpStatus(200), mockMatched = true)
    check(kit.beginNetwork("https://fixture.invalid/private") == null)

    val rows = logRows().drop(2)
    check(rows.map { it["event"] } == listOf(
        "network.request.started", "action.ran", "storage.save.succeeded", "storage.save.failed", "storage.readback",
        "action.ran", "network.request.completed",
    ))
    check(rows.map { it["traceId"] } == listOf(second, second, second, second, second, third, second))
    check(rows[2]["fields"] == mapOf("storageKey" to "counter"))
    check(rows[4]["fields"] == mapOf("storageKey" to "counter", "matched" to true))
    val completion = rows.last()["fields"] as Map<*, *>
    check(completion["latencyMs"] is Int && (completion["latencyMs"] as Int) in 0..3_600_000)
    check(completion - "latencyMs" == mapOf(
        "endpoint" to "profile", "statusClass" to "none", "retries" to 0, "cancelled" to true, "mockMatched" to false,
    ))
    check("private" !in kit.snapshot().toString())
    check(kit.handle("reset", emptyMap())["ok"] == true && logRows().isEmpty())
    kit.log("action.ran")
    check(logRows().single()["sequence"] == (rows.last()["sequence"] as Int) + 1)
}

@Suppress("UNCHECKED_CAST")
private fun testInspectAndActions() {
    var status = RuntimeLoginStatus.SIGNED_OUT
    var alias: String? = null
    var route = "home"
    var profileResult = "idle"

    val kit = RuntimeKit()
    kit.observeLogin(setOf("demo-a", "demo-b")) { status to alias }
    kit.observeRoute(setOf("home", "profile", "settings")) { route }
    kit.observeStorage(
        "profileResult",
        RuntimeField.SymbolField(setOf("idle", "success", "timeout", "http-500", "mock-miss")),
    ) { RuntimeValue.SymbolValue(profileResult) }

    kit.registerAction("login", mapOf("alias" to setOf("demo-a", "demo-b"))) { args ->
        status = RuntimeLoginStatus.SIGNED_IN
        alias = args.getValue("alias")
    }
    kit.registerAction("switch-account", mapOf("alias" to setOf("demo-a", "demo-b"))) { args ->
        status = RuntimeLoginStatus.SIGNED_IN
        alias = args.getValue("alias")
    }
    kit.registerAction("logout") {
        status = RuntimeLoginStatus.SIGNED_OUT
        alias = null
    }
    kit.registerAction("expire") {
        status = RuntimeLoginStatus.EXPIRED
    }
    kit.registerAction("route", mapOf("route" to setOf("home", "profile", "settings"))) { args ->
        route = args.getValue("route")
    }

    val inspect = kit.handle("inspect", emptyMap())
    check(inspect["ok"] == true) { "inspect should succeed" }
    val snap0 = inspect["snapshot"] as Map<String, Any?>
    val login0 = snap0["login"] as Map<String, Any?>
    check(login0["status"] == "signed-out") { "initial login status should be signed-out" }
    check(login0["alias"] == null) { "initial alias should be null" }
    check(snap0["route"] == "home") { "initial route should be home" }
    check((snap0["actions"] as List<String>) == listOf("expire", "login", "logout", "route", "switch-account"))

    val loginRes = kit.handle("perform", mapOf("name" to "login", "args" to mapOf("alias" to "demo-a")))
    check(loginRes["ok"] == true)
    val login1 = (loginRes["snapshot"] as Map<String, Any?>)["login"] as Map<String, Any?>
    check(login1["status"] == "signed-in" && login1["alias"] == "demo-a")

    val badAlias = kit.handle("perform", mapOf("name" to "login", "args" to mapOf("alias" to "evil")))
    check(badAlias["ok"] == false)
    check((badAlias["error"] as Map<String, Any?>)["code"] == "INVALID_ARGUMENTS")

    val routeRes = kit.handle("perform", mapOf("name" to "route", "args" to mapOf("route" to "profile")))
    check(routeRes["ok"] == true)
    check((routeRes["snapshot"] as Map<String, Any?>)["route"] == "profile")

    val expireRes = kit.handle("perform", mapOf("name" to "expire"))
    check(expireRes["ok"] == true)
    val login2 = (expireRes["snapshot"] as Map<String, Any?>)["login"] as Map<String, Any?>
    check(login2["status"] == "expired" && login2["alias"] == "demo-a")

    val logoutRes = kit.handle("perform", mapOf("name" to "logout"))
    check(logoutRes["ok"] == true)
    val login3 = (logoutRes["snapshot"] as Map<String, Any?>)["login"] as Map<String, Any?>
    check(login3["status"] == "signed-out" && login3["alias"] == null)

    profileResult = "success"
    val storage = (kit.snapshot()["storage"] as Map<String, Any?>)
    check(storage["profileResult"] == "success")
}

@Suppress("UNCHECKED_CAST")
private fun testMockNetworkAndReset() {
    var resetCalled = false
    val kit = RuntimeKit()
    kit.registerEndpoint(
        name = "profile",
        successBody = "{\"alias\":\"demo-a\"}".encodeToByteArray(),
        failureBody = "{\"error\":\"boom\"}".encodeToByteArray(),
    )
    kit.registerReset { resetCalled = true }

    // Without mock outcome, transport denies and increments misses
    check(kit.response("profile") is RuntimeNetworkResult.Denied)
    var net = (kit.snapshot()["network"] as Map<String, Any?>)["profile"] as Map<String, Any?>
    check(net["hits"] == 0 && net["misses"] == 1 && net["outcome"] == null)

    // Configure success
    check(kit.handle("mock", mapOf("endpoint" to "profile", "outcome" to "success"))["ok"] == true)
    val okResp = kit.response("profile")
    check(okResp is RuntimeNetworkResult.Response && okResp.status == 200)

    // Configure http-500
    check(kit.handle("mock", mapOf("endpoint" to "profile", "outcome" to "http-500"))["ok"] == true)
    val errResp = kit.response("profile")
    check(errResp is RuntimeNetworkResult.Response && errResp.status == 500)

    // Configure timeout
    check(kit.handle("mock", mapOf("endpoint" to "profile", "outcome" to "timeout"))["ok"] == true)
    check(kit.response("profile") is RuntimeNetworkResult.Timeout)

    // Clear mock
    check(kit.handle("mock", mapOf("endpoint" to "profile", "outcome" to "clear"))["ok"] == true)
    check(kit.response("profile") is RuntimeNetworkResult.Denied)

    net = (kit.snapshot()["network"] as Map<String, Any?>)["profile"] as Map<String, Any?>
    check(net["hits"] == 3 && net["misses"] == 2 && net["outcome"] == null)

    // Unknown endpoint
    val unknown = kit.handle("mock", mapOf("endpoint" to "other", "outcome" to "success"))
    check(unknown["ok"] == false)
    check((unknown["error"] as Map<String, Any?>)["code"] == "UNKNOWN_ENDPOINT")

    // Reset clears network counters, outcome, logs, and invokes reset handler
    val resetRes = kit.handle("reset", emptyMap())
    check(resetRes["ok"] == true && resetCalled)
    net = ((resetRes["snapshot"] as Map<String, Any?>)["network"] as Map<String, Any?>)["profile"] as Map<String, Any?>
    check(net["hits"] == 0 && net["misses"] == 0 && net["outcome"] == null)
}

@Suppress("UNCHECKED_CAST")
private fun testBoundedRedactedLogs() {
    val kit = RuntimeKit(maxLogs = 3)
    kit.registerLog(
        event = "profile.fetch",
        fields = mapOf(
            "outcome" to RuntimeField.SymbolField(setOf("success", "timeout")),
            "secret" to RuntimeField.RedactedField,
            "code" to RuntimeField.IntField,
        ),
    )

    for (i in 1..5) {
        kit.log(
            event = "profile.fetch",
            level = RuntimeLogLevel.INFO,
            fields = mapOf(
                "outcome" to RuntimeValue.SymbolValue(if (i % 2 == 0) "success" else "disallowed"),
                "secret" to RuntimeValue.SymbolValue("top-secret-$i"),
                "code" to RuntimeValue.IntValue(i),
            ),
        )
    }

    val logs = kit.snapshot()["logs"] as List<Map<String, Any?>>
    check(logs.size == 3) { "logs must be bounded to maxLogs" }
    check(logs.map { it["sequence"] } == listOf(3, 4, 5))
    val firstFields = logs[0]["fields"] as Map<String, Any?>
    check(firstFields["outcome"] == "[REDACTED]")
    check(firstFields["secret"] == "[REDACTED]")
    check(firstFields["code"] == 3)
    val secondFields = logs[1]["fields"] as Map<String, Any?>
    check(secondFields["outcome"] == "success")
    check(secondFields["secret"] == "[REDACTED]")
}

@Suppress("UNCHECKED_CAST")
private fun testEnvelopeValidation() {
    val kit = RuntimeKit()
    val validId = "0123456789abcdef0123456789abcdef"
    check(RuntimeKit.validRequestId(validId) == validId)
    check(RuntimeKit.validRequestId("0123456789ABCDEF0123456789abcdef") == null)
    check(RuntimeKit.validRequestId("short") == null)

    val ok = kit.handleEnvelope(mapOf("id" to validId, "action" to "inspect", "params" to emptyMap<String, Any?>()))
    check(ok != null && ok["id"] == validId && ok["ok"] == true)

    val bad = kit.handleEnvelope(mapOf("id" to validId, "action" to "inspect"))
    check(bad != null && bad["id"] == validId && bad["ok"] == false)
    check((bad["error"] as Map<String, Any?>)["code"] == "INVALID_REQUEST")

    val ignored = kit.handleEnvelope(mapOf("id" to "not-hex", "action" to "inspect", "params" to emptyMap<String, Any?>()))
    check(ignored == null)
}
