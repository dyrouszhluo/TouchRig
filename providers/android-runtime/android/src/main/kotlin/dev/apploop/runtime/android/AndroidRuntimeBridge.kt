package dev.apploop.runtime.android

import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.os.Handler
import android.os.Looper
import android.os.Process
import dev.apploop.runtime.RuntimeKit
import dev.apploop.runtime.RuntimeStreamClient
import dev.apploop.runtime.RuntimeStreamConfig
import dev.apploop.runtime.RuntimeStreamJson
import dev.apploop.runtime.RuntimeStreamProcess
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream

/**
 * Debug-only Android file and optional live bridge for [RuntimeKit].
 *
 * Activates only when launched with boolean Intent extra `apploopRuntime=true`.
 * Uses private app storage `files/AppLoopRuntime/` (`ready.json`, `request.json`, `response.json`),
 * reachable on debuggable builds via `adb exec-out run-as <applicationId>`.
 */
class AndroidRuntimeBridge private constructor(
    private val directory: File,
    private val appId: String,
    private val runtime: RuntimeKit,
    private val debuggerEvidence: DebuggerEvidence,
) {
    companion object {
        const val EXTRA_APPLOOP_RUNTIME: String = "apploopRuntime"
        const val DIRECTORY_NAME: String = "AppLoopRuntime"
        private const val POLL_INTERVAL_MS: Long = 100L
        private val process by lazy(LazyThreadSafetyMode.NONE) { RuntimeStreamProcess() }
        private val debuggerEvidence by lazy(LazyThreadSafetyMode.NONE) { DebuggerEvidence() }
        private val completed = HashSet<String>()
        private var pendingResponse: Pair<String, ByteArray>? = null
        private var streamConfiguration: RuntimeStreamConfig? = null
        private var activeBridge: AndroidRuntimeBridge? = null

        fun isOptedIn(intent: Intent?): Boolean {
            return intent?.getBooleanExtra(EXTRA_APPLOOP_RUNTIME, false) == true
        }

        /**
         * Starts the bridge on the main thread if and only if [intent] has `apploopRuntime=true`.
         * Returns null when not opted in.
         */
        fun startIfOptedIn(
            context: Context,
            intent: Intent?,
            runtime: RuntimeKit,
        ): AndroidRuntimeBridge? {
            val debuggable = context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0
            if (!debuggable || !isOptedIn(intent)) return null
            val dir = File(context.applicationContext.filesDir, DIRECTORY_NAME)
            val bridge = AndroidRuntimeBridge(dir, context.packageName, runtime, debuggerEvidence)
            bridge.start()
            return bridge
        }
    }

    private val requestFile = File(directory, "request.json")
    private val responseFile = File(directory, "response.json")
    private val readyFile = File(directory, "ready.json")
    private val streamFile = File(directory, "stream.json")
    private val claimedStreamFile = File(directory, "stream.json.incoming")
    private val handler = Handler(Looper.getMainLooper())
    private var stream: RuntimeStreamClient? = null
    private var running = false

    private val pollRunnable = object : Runnable {
        override fun run() {
            if (!running) return
            pollOnce()
            handler.postDelayed(this, POLL_INTERVAL_MS)
        }
    }

    fun start() {
        check(Looper.myLooper() == Looper.getMainLooper()) {
            "AndroidRuntimeBridge must start on the main thread."
        }
        if (running) return
        activeBridge?.stop()
        runtime.lockRegistrations()
        if (!directory.exists() && !directory.mkdirs()) {
            throw IllegalStateException("Could not create AppLoopRuntime directory.")
        }
        readJsonObject(responseFile)?.let { existing ->
            RuntimeKit.validRequestId(existing.opt("id"))?.let { completed.add(it) }
        }
        val readyBytes = JSONObject()
            .put("version", RuntimeKit.PROTOCOL_VERSION)
            .put("stream", RuntimeKit.PROTOCOL_VERSION)
            .put("pid", Process.myPid())
            .put("debuggerProbe", 1)
            .put("processInstance", process.instance)
            .toString()
            .encodeToByteArray()
        writeAtomic(readyFile, readyBytes)
        running = true
        activeBridge = this
        claimedStreamFile.delete()
        runtime.setPublishListener { stream?.publish() }
        pollOnce()
        if (stream == null) streamConfiguration?.let(::connect)
        handler.postDelayed(pollRunnable, POLL_INTERVAL_MS)
    }

    /** Retain the current lease in memory when replacing the opted-in Activity on recreation. */
    fun stop(retainStreamConfiguration: Boolean = false) {
        if (!running) return
        running = false
        handler.removeCallbacks(pollRunnable)
        runtime.setPublishListener(null)
        stream?.close()
        stream = null
        activeBridge = null
        if (!retainStreamConfiguration) streamConfiguration = null
    }

    fun pollOnce() {
        check(Looper.myLooper() == Looper.getMainLooper()) {
            "AndroidRuntimeBridge.pollOnce must run on the main thread."
        }
        if (!running) return
        consumeStreamConfiguration()?.let(::connect)
        flushPendingResponse()
        if (pendingResponse != null) return

        val raw = readJsonObject(requestFile) ?: return
        val id = RuntimeKit.validRequestId(raw.opt("id")) ?: return
        if (id in completed) return

        val envelope = AndroidRuntimeJson.toMap(raw)
        val action = envelope["action"]
        val mutation = action == "perform" || action == "mock" || action == "reset"
        val duplicate = if (mutation) !process.recordMutation(id) else process.hasMutation(id)
        val reply = if (duplicate) {
            mapOf(
                "id" to id,
                "ok" to false,
                "error" to mapOf("code" to "INVALID_REQUEST", "message" to "Duplicate runtime request."),
            )
        } else {
            runtime.handleEnvelope(envelope) ?: return
        }
        val encoded = AndroidRuntimeJson.encode(reply).encodeToByteArray()
        pendingResponse = id to encoded
        flushPendingResponse()
    }

    private fun consumeStreamConfiguration(): RuntimeStreamConfig? {
        // The host publishes by atomic rename. Claim the file before reading so rotation can
        // install a replacement while we consume this lease.
        if (!streamFile.renameTo(claimedStreamFile)) return null
        val raw = readJsonObject(claimedStreamFile)
        if (!claimedStreamFile.delete()) return null
        val port = raw?.opt("port") as? Int ?: return null
        val key = raw.opt("key") as? String ?: return null
        return try {
            RuntimeStreamConfig(port, key)
        } catch (_: IllegalArgumentException) {
            null
        }
    }

    private fun connect(configuration: RuntimeStreamConfig) {
        stream?.close()
        streamConfiguration = configuration
        val client = RuntimeStreamClient(
            config = configuration,
            process = process,
            appId = appId,
            pid = Process.myPid(),
            runtime = runtime,
            json = AndroidRuntimeJson,
            dispatch = { handler.post(it) },
            probeDebugger = debuggerEvidence::sample,
            onHostClose = {
                if (streamConfiguration === configuration) {
                    activeBridge?.stream?.close()
                    activeBridge?.stream = null
                    streamConfiguration = null
                }
            },
        )
        stream = client
        client.start()
    }

    private fun flushPendingResponse() {
        val pending = pendingResponse ?: return
        try {
            writeAtomic(responseFile, pending.second)
            completed.add(pending.first)
            pendingResponse = null
        } catch (_: Throwable) {
            // Retry writing the reply on the next tick without re-running the action.
        }
    }

    private fun writeAtomic(target: File, bytes: ByteArray) {
        val tmp = File(directory, "${target.name}.tmp")
        FileOutputStream(tmp).use { out ->
            out.write(bytes)
            out.fd.sync()
        }
        if (!tmp.renameTo(target)) {
            tmp.delete()
            throw IllegalStateException("Atomic rename failed.")
        }
    }

    private fun readJsonObject(file: File): JSONObject? {
        if (!file.isFile) return null
        return try {
            val bytes = FileInputStream(file).use { input ->
                val limit = RuntimeKit.MAX_REQUEST_BYTES
                val buffer = ByteArray(limit + 1)
                var total = 0
                while (total < buffer.size) {
                    val n = input.read(buffer, total, buffer.size - total)
                    if (n <= 0) break
                    total += n
                }
                if (total > limit) return null
                buffer.copyOf(total)
            }
            JSONObject(bytes.decodeToString())
        } catch (_: Throwable) {
            null
        }
    }

}

private object AndroidRuntimeJson : RuntimeStreamJson {
    override fun decode(text: String): Map<String, Any?> = toMap(JSONObject(text))

    override fun encode(value: Map<String, Any?>): String = mapToJsonObject(value).toString()

    fun toMap(obj: JSONObject): Map<String, Any?> {
        val result = linkedMapOf<String, Any?>()
        val keys = obj.keys()
        while (keys.hasNext()) {
            val key = keys.next()
            result[key] = fromJsonValue(obj.opt(key))
        }
        return result
    }

    private fun jsonArrayToList(arr: JSONArray): List<Any?> {
        val result = ArrayList<Any?>(arr.length())
        for (i in 0 until arr.length()) {
            result.add(fromJsonValue(arr.opt(i)))
        }
        return result
    }

    private fun fromJsonValue(value: Any?): Any? = when (value) {
        null, JSONObject.NULL -> null
        is JSONObject -> toMap(value)
        is JSONArray -> jsonArrayToList(value)
        else -> value
    }

    private fun mapToJsonObject(map: Map<*, *>): JSONObject {
        val obj = JSONObject()
        for ((k, v) in map) {
            if (k is String) {
                obj.put(k, toJsonValue(v))
            }
        }
        return obj
    }

    private fun listToJsonArray(list: Iterable<*>): JSONArray {
        val arr = JSONArray()
        for (item in list) {
            arr.put(toJsonValue(item))
        }
        return arr
    }

    private fun toJsonValue(value: Any?): Any = when (value) {
        null -> JSONObject.NULL
        is Map<*, *> -> mapToJsonObject(value)
        is Iterable<*> -> listToJsonArray(value)
        else -> value
    }
}
