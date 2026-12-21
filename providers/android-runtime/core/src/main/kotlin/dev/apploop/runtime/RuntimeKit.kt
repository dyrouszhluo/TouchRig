package dev.apploop.runtime

import java.util.concurrent.atomic.AtomicInteger

/**
 * Typed values accepted by RuntimeKit storage and log projections.
 * Pure Kotlin: no Android framework dependencies.
 */
sealed class RuntimeValue {
    data class BooleanValue(val value: Boolean) : RuntimeValue()
    data class IntValue(val value: Int) : RuntimeValue()
    data class SymbolValue(val value: String) : RuntimeValue()
}

/**
 * Allowlist / redaction schema for a storage or log field.
 */
sealed class RuntimeField {
    object BooleanField : RuntimeField()
    object IntField : RuntimeField()
    data class SymbolField(val allowed: Set<String>) : RuntimeField()
    object RedactedField : RuntimeField()

    internal fun project(value: RuntimeValue): Any? = when (this) {
        is BooleanField -> (value as? RuntimeValue.BooleanValue)?.value
        is IntField -> (value as? RuntimeValue.IntValue)?.value
        is SymbolField -> (value as? RuntimeValue.SymbolValue)?.value?.takeIf { it in allowed }
        is RedactedField -> null
    }
}

enum class RuntimeLoginStatus(val wireValue: String) {
    SIGNED_OUT("signed-out"),
    SIGNED_IN("signed-in"),
    EXPIRED("expired"),
    UNKNOWN("unknown"),
}

enum class RuntimeLogLevel(val wireValue: String) {
    INFO("info"),
    WARNING("warning"),
    ERROR("error"),
}

sealed class RuntimeNetworkResult {
    class Response(val status: Int, val body: ByteArray) : RuntimeNetworkResult()
    object Timeout : RuntimeNetworkResult()
    object Denied : RuntimeNetworkResult()
}

sealed class RuntimeNetworkCompletion {
    data class HttpStatus(val status: Int) : RuntimeNetworkCompletion()
    object TransportFailure : RuntimeNetworkCompletion()
    object Cancelled : RuntimeNetworkCompletion()

    internal val statusClass: String
        get() = if (this is HttpStatus && status in 100..599) "${status / 100}xx" else "none"
}

sealed class RuntimeStorageObservation {
    object SaveSucceeded : RuntimeStorageObservation()
    object SaveFailed : RuntimeStorageObservation()
    data class Readback(val matched: Boolean) : RuntimeStorageObservation()
}

/**
 * Pure Kotlin debug-only RuntimeKit core.
 *
 * Exposes app-registered observations, test actions, a bounded redacted event log,
 * and an allowlisted mock network transport. Never leaks arbitrary app text or host paths.
 */
class RuntimeKit(
    private val maxLogs: Int = DEFAULT_MAX_LOGS,
) {
    class TraceContext internal constructor(private val owner: Any, private val id: String) {
        internal fun idFor(candidate: Any): String? = id.takeIf { owner === candidate }
    }

    class NetworkObservation internal constructor(
        private val owner: Any,
        internal val endpoint: String,
        internal val trace: TraceContext?,
    ) {
        private val startedAt = System.nanoTime()
        private var finished = false

        internal fun finish(candidate: Any): Long? {
            if (owner !== candidate || finished) return null
            finished = true
            return (System.nanoTime() - startedAt) / 1_000_000
        }
    }

    companion object {
        const val PROTOCOL_VERSION: Int = 1
        const val DEFAULT_MAX_LOGS: Int = 100
        const val MAX_REQUEST_BYTES: Int = 16_384
        const val REDACTED_PLACEHOLDER: String = "[REDACTED]"

        private const val MAX_IDENTIFIER_BYTES: Int = 64

        fun validRequestId(raw: Any?): String? {
            val id = raw as? String ?: return null
            if (id.length != 32) return null
            for (ch in id) {
                val ok = (ch in '0'..'9') || (ch in 'a'..'f')
                if (!ok) return null
            }
            return id
        }

        internal fun isValidIdentifier(name: String): Boolean {
            val bytes = name.encodeToByteArray()
            if (bytes.isEmpty() || bytes.size > MAX_IDENTIFIER_BYTES) return false
            for (b in bytes) {
                val c = b.toInt() and 0xFF
                val ok = (c in 48..57) || (c in 65..90) || (c in 97..122) || c == 45 || c == 46 || c == 95
                if (!ok) return false
            }
            return true
        }
    }

    private enum class Outcome(val wireValue: String) {
        SUCCESS("success"),
        HTTP_500("http-500"),
        TIMEOUT("timeout");

        companion object {
            fun fromWire(value: String): Outcome? = entries.firstOrNull { it.wireValue == value }
        }
    }

    private class Endpoint(
        val success: ByteArray,
        val failure: ByteArray,
        var outcome: Outcome? = null,
        var hits: Int = 0,
        var misses: Int = 0,
    )

    private class Action(
        val arguments: Map<String, Set<String>>,
        val perform: (Map<String, String>) -> Unit,
    )

    private class Failure(
        val code: String,
        override val message: String,
    ) : RuntimeException(message) {
        companion object {
            val invalidArguments = Failure(
                code = "INVALID_ARGUMENTS",
                message = "Arguments do not match the registered operation.",
            )
        }
    }

    private var locked: Boolean = false
    private var loginReader: (() -> Pair<RuntimeLoginStatus, String?>)? = null
    private var routeReader: (() -> String?)? = null
    private val storageReaders: MutableMap<String, () -> Any?> = linkedMapOf()
    private val logSchemas: MutableMap<String, Map<String, RuntimeField>> = linkedMapOf()
    private val logs: ArrayDeque<Map<String, Any>> = ArrayDeque()
    private var logSequence = AtomicInteger()
    private val endpoints: MutableMap<String, Endpoint> = linkedMapOf()
    private val actions: MutableMap<String, Action> = linkedMapOf()
    private var resetHandler: (() -> Unit)? = null
    private var publishListener: (() -> Unit)? = null
    private val traceOwner = Any()
    private var activeTraceId: String? = null

    init {
        require(maxLogs > 0) { "maxLogs must be positive." }
    }

    fun lockRegistrations() {
        locked = true
    }

    /** Attaches the Debug transport to notifications from this kit. Call on the owning thread. */
    fun setPublishListener(listener: (() -> Unit)?) {
        publishListener = listener
    }

    internal fun useLogSequence(processSequence: AtomicInteger) {
        if (logSequence === processSequence) return
        // Reserve numbers for logs produced before this kit attached to the stream.
        val offset = processSequence.getAndAdd(logSequence.get())
        if (offset != 0) {
            val rebased = logs.map { row ->
                val sequence = row.getValue("sequence") as Int
                row + ("sequence" to (sequence + offset))
            }
            logs.clear()
            logs.addAll(rebased)
        }
        logSequence = processSequence
    }

    /** Captures a new snapshot after app-owned state changes. Call on the owning thread. */
    fun publish() {
        publishListener?.invoke()
    }

    fun observeLogin(
        aliases: Set<String>,
        read: () -> Pair<RuntimeLoginStatus, String?>,
    ) {
        checkRegistration(aliases)
        val allowed = aliases.toSet()
        loginReader = {
            val (status, alias) = read()
            if ((status == RuntimeLoginStatus.SIGNED_IN || status == RuntimeLoginStatus.EXPIRED) &&
                alias != null && alias in allowed
            ) {
                status to alias
            } else {
                status to null
            }
        }
    }

    fun observeRoute(
        identifiers: Set<String>,
        read: () -> String?,
    ) {
        checkRegistration(identifiers)
        val allowed = identifiers.toSet()
        routeReader = { read()?.takeIf { it in allowed } }
    }

    fun observeStorage(
        key: String,
        field: RuntimeField,
        read: () -> RuntimeValue?,
    ) {
        checkRegistration(listOf(key))
        checkSymbols(field)
        storageReaders[key] = { read()?.let { field.project(it) } }
    }

    fun registerLog(
        event: String,
        fields: Map<String, RuntimeField> = emptyMap(),
    ) {
        checkRegistration(listOf(event) + fields.keys)
        fields.values.forEach(::checkSymbols)
        logSchemas[event] = fields.toMap()
    }

    fun log(
        event: String,
        level: RuntimeLogLevel = RuntimeLogLevel.INFO,
        fields: Map<String, RuntimeValue> = emptyMap(),
    ) {
        val schema = logSchemas[event] ?: return
        val projected = linkedMapOf<String, Any>()
        for ((name, rule) in schema) {
            val raw = fields[name] ?: continue
            projected[name] = rule.project(raw) ?: REDACTED_PLACEHOLDER
        }
        appendLog(event, level, projected)
    }

    /** Capture on the owning thread before scheduling a callback. This context belongs to this kit. */
    fun captureTrace(): TraceContext? = activeTraceId?.let { TraceContext(traceOwner, it) }

    /** Apply a captured trace for the synchronous body of a callback on the owning thread. */
    fun <T> withTrace(trace: TraceContext?, block: () -> T): T = withTraceId(trace?.idFor(traceOwner), block)

    /** Begin observing a registered endpoint on the owning thread before starting app-owned work. */
    fun beginNetwork(endpoint: String): NetworkObservation? {
        if (endpoint !in endpoints) return null
        val observation = NetworkObservation(traceOwner, endpoint, captureTrace())
        appendLog("network.request.started", RuntimeLogLevel.INFO, mapOf("endpoint" to endpoint))
        return observation
    }

    /** Finish an observation once, including after an asynchronous request returns to the owning thread. */
    fun finishNetwork(
        observation: NetworkObservation?,
        completion: RuntimeNetworkCompletion,
        retries: Int = 0,
        mockMatched: Boolean,
    ) {
        val elapsedMs = observation?.finish(traceOwner) ?: return
        withTrace(observation.trace) {
            appendLog(
                "network.request.completed", RuntimeLogLevel.INFO,
                mapOf(
                    "endpoint" to observation.endpoint,
                    "statusClass" to completion.statusClass,
                    "latencyMs" to elapsedMs.coerceIn(0, 3_600_000).toInt(),
                    "retries" to retries.coerceIn(0, 100),
                    "cancelled" to (completion == RuntimeNetworkCompletion.Cancelled),
                    "mockMatched" to mockMatched,
                ),
            )
        }
    }

    /** Report an app-confirmed write outcome or a comparison after reading registered storage. */
    fun recordStorage(key: String, observation: RuntimeStorageObservation) {
        if (key !in storageReaders) return
        when (observation) {
            RuntimeStorageObservation.SaveSucceeded ->
                appendLog("storage.save.succeeded", RuntimeLogLevel.INFO, mapOf("storageKey" to key))
            RuntimeStorageObservation.SaveFailed ->
                appendLog("storage.save.failed", RuntimeLogLevel.WARNING, mapOf("storageKey" to key))
            is RuntimeStorageObservation.Readback -> appendLog(
                "storage.readback", RuntimeLogLevel.INFO,
                mapOf("storageKey" to key, "matched" to observation.matched),
            )
        }
    }

    private fun appendLog(event: String, level: RuntimeLogLevel, fields: Map<String, Any>) {
        val row = linkedMapOf(
            "sequence" to logSequence.incrementAndGet(),
            "event" to event,
            "level" to level.wireValue,
            "fields" to fields,
        )
        activeTraceId?.let { row["traceId"] = it }
        logs.addLast(row)
        while (logs.size > maxLogs) {
            logs.removeFirst()
        }
        publish()
    }

    private fun <T> withTraceId(id: String?, block: () -> T): T {
        val previous = activeTraceId
        activeTraceId = id
        try {
            return block()
        } finally {
            activeTraceId = previous
        }
    }

    fun registerEndpoint(
        name: String,
        successBody: ByteArray,
        failureBody: ByteArray = ByteArray(0),
    ) {
        checkRegistration(listOf(name))
        endpoints[name] = Endpoint(
            success = successBody.copyOf(),
            failure = failureBody.copyOf(),
        )
    }

    /**
     * Test transport for registered endpoints. Denied requests never contact a backend.
     */
    fun response(endpoint: String): RuntimeNetworkResult {
        val registered = endpoints[endpoint] ?: return RuntimeNetworkResult.Denied
        val outcome = registered.outcome
        if (outcome == null) {
            registered.misses += 1
            publish()
            return RuntimeNetworkResult.Denied
        }
        registered.hits += 1
        publish()
        return when (outcome) {
            Outcome.SUCCESS -> RuntimeNetworkResult.Response(200, registered.success.copyOf())
            Outcome.HTTP_500 -> RuntimeNetworkResult.Response(500, registered.failure.copyOf())
            Outcome.TIMEOUT -> RuntimeNetworkResult.Timeout
        }
    }

    fun registerAction(
        name: String,
        arguments: Map<String, Set<String>> = emptyMap(),
        perform: (Map<String, String>) -> Unit,
    ) {
        checkRegistration(listOf(name) + arguments.keys)
        arguments.values.forEach(::checkRegistration)
        actions[name] = Action(
            arguments = arguments.mapValues { it.value.toSet() },
            perform = perform,
        )
    }

    fun registerReset(perform: () -> Unit) {
        checkRegistration(emptyList())
        resetHandler = perform
    }

    /**
     * Dispatches a decoded request envelope `{id, action, params}` and returns
     * `{id, ok: true, snapshot}` or `{id, ok: false, error: {code, message}}`.
     * Returns null if the request has no valid 32-char lowercase hex `id`.
     */
    fun handleEnvelope(envelope: Map<String, Any?>): Map<String, Any?>? = handleEnvelope(envelope, false)

    internal fun handleAuthenticatedStreamEnvelope(envelope: Map<String, Any?>): Map<String, Any?>? =
        handleEnvelope(envelope, true)

    private fun handleEnvelope(envelope: Map<String, Any?>, authenticated: Boolean): Map<String, Any?>? {
        val id = validRequestId(envelope["id"]) ?: return null
        val keys = envelope.keys
        val action = envelope["action"] as? String
        @Suppress("UNCHECKED_CAST")
        val params = envelope["params"] as? Map<String, Any?>
        val result: MutableMap<String, Any?> = if (
            keys == setOf("id", "action", "params") && action != null && params != null
        ) {
            handle(action, params, id.takeIf { authenticated }).toMutableMap()
        } else {
            linkedMapOf(
                "ok" to false,
                "error" to linkedMapOf(
                    "code" to "INVALID_REQUEST",
                    "message" to "Use an action and a params object.",
                ),
            )
        }
        result["id"] = id
        return result
    }

    fun handle(action: String, params: Map<String, Any?>): Map<String, Any?> = handle(action, params, null)

    private fun handle(action: String, params: Map<String, Any?>, actionTraceId: String?): Map<String, Any?> {
        return try {
            when (action) {
                "inspect" -> {
                    if (params.isNotEmpty()) throw Failure.invalidArguments
                }
                "perform" -> performAction(params, actionTraceId)
                "mock" -> configureMock(params)
                "reset" -> {
                    if (params.isNotEmpty()) throw Failure.invalidArguments
                    withTraceId(actionTraceId) { resetHandler?.invoke() }
                    for (endpoint in endpoints.values) {
                        endpoint.outcome = null
                        endpoint.hits = 0
                        endpoint.misses = 0
                    }
                    // Stream readers deduplicate log sequences for the lifetime of this process.
                    logs.clear()
                }
                else -> throw Failure(
                    code = "UNKNOWN_ACTION",
                    message = "The runtime operation is not registered.",
                )
            }
            val result = linkedMapOf(
                "ok" to true,
                "snapshot" to snapshot(),
            )
            if (action != "inspect") publish()
            result
        } catch (failure: Failure) {
            linkedMapOf(
                "ok" to false,
                "error" to linkedMapOf(
                    "code" to failure.code,
                    "message" to failure.message,
                ),
            )
        } catch (_: Throwable) {
            linkedMapOf(
                "ok" to false,
                "error" to linkedMapOf(
                    "code" to "ACTION_FAILED",
                    "message" to "The app could not complete the test action.",
                ),
            )
        }
    }

    fun snapshot(): Map<String, Any?> {
        val (status, alias) = loginReader?.invoke() ?: (RuntimeLoginStatus.UNKNOWN to null)
        val storageMap = linkedMapOf<String, Any>()
        for ((key, reader) in storageReaders) {
            val value = reader()
            if (value != null) {
                storageMap[key] = value
            }
        }
        val networkMap = linkedMapOf<String, Any>()
        for ((name, endpoint) in endpoints) {
            networkMap[name] = linkedMapOf<String, Any?>(
                "hits" to endpoint.hits,
                "misses" to endpoint.misses,
                "outcome" to endpoint.outcome?.wireValue,
            )
        }
        return linkedMapOf(
            "login" to linkedMapOf<String, Any?>(
                "status" to status.wireValue,
                "alias" to alias,
            ),
            "route" to routeReader?.invoke(),
            "storage" to storageMap,
            "network" to networkMap,
            "logs" to logs.toList(),
            "actions" to actions.keys.sorted(),
        )
    }

    private fun performAction(params: Map<String, Any?>, traceId: String?) {
        if (!params.keys.all { it == "name" || it == "args" }) {
            throw Failure.invalidArguments
        }
        val name = params["name"] as? String ?: throw Failure.invalidArguments
        val action = actions[name] ?: throw Failure(
            code = "UNKNOWN_ACTION",
            message = "The test action is not registered.",
        )
        val rawArgs = params["args"]
        val decodedArgs: Map<String, String> = if (rawArgs == null) {
            if (params.containsKey("args")) throw Failure.invalidArguments
            emptyMap()
        } else {
            val map = rawArgs as? Map<*, *> ?: throw Failure.invalidArguments
            val result = linkedMapOf<String, String>()
            for ((k, v) in map) {
                if (k !is String || v !is String) throw Failure.invalidArguments
                result[k] = v
            }
            result
        }
        if (decodedArgs.keys != action.arguments.keys) {
            throw Failure.invalidArguments
        }
        for ((key, value) in decodedArgs) {
            val allowed = action.arguments[key] ?: throw Failure.invalidArguments
            if (value !in allowed) throw Failure.invalidArguments
        }
        withTraceId(traceId) { action.perform(decodedArgs) }
    }

    private fun configureMock(params: Map<String, Any?>) {
        if (params.keys != setOf("endpoint", "outcome")) {
            throw Failure.invalidArguments
        }
        val name = params["endpoint"] as? String ?: throw Failure.invalidArguments
        val requested = params["outcome"] as? String ?: throw Failure.invalidArguments
        val endpoint = endpoints[name] ?: throw Failure(
            code = "UNKNOWN_ENDPOINT",
            message = "The endpoint is not registered.",
        )
        if (requested == "clear") {
            endpoint.outcome = null
            return
        }
        val outcome = Outcome.fromWire(requested) ?: throw Failure.invalidArguments
        endpoint.outcome = outcome
    }

    private fun checkRegistration(names: Iterable<String>) {
        check(!locked) { "Cannot register RuntimeKit items after the bridge has started." }
        for (name in names) {
            check(isValidIdentifier(name)) {
                "Register fixed identifiers of at most 64 ASCII letters, digits, dots, underscores or hyphens."
            }
        }
    }

    private fun checkSymbols(field: RuntimeField) {
        if (field is RuntimeField.SymbolField) {
            checkRegistration(field.allowed)
        }
    }
}
