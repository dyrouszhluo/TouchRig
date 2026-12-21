package dev.apploop.runtime.android

import android.content.Context
import android.content.Intent
import android.os.Handler
import android.os.Looper
import dev.apploop.runtime.RuntimeKit
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream

/**
 * Debug-only Android file bridge for [RuntimeKit].
 *
 * Activates only when launched with boolean Intent extra `apploopRuntime=true`.
 * Uses private app storage `files/AppLoopRuntime/` (`ready.json`, `request.json`, `response.json`),
 * reachable on debuggable builds via `adb exec-out run-as <applicationId>`.
 */
class AndroidRuntimeBridge private constructor(
    private val directory: File,
    private val runtime: RuntimeKit,
) {
    companion object {
        const val EXTRA_APPLOOP_RUNTIME: String = "apploopRuntime"
        const val DIRECTORY_NAME: String = "AppLoopRuntime"
        private const val POLL_INTERVAL_MS: Long = 100L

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
            if (!isOptedIn(intent)) return null
            val dir = File(context.applicationContext.filesDir, DIRECTORY_NAME)
            val bridge = AndroidRuntimeBridge(dir, runtime)
            bridge.start()
            return bridge
        }
    }

    private val requestFile = File(directory, "request.json")
    private val responseFile = File(directory, "response.json")
    private val readyFile = File(directory, "ready.json")
    private val handler = Handler(Looper.getMainLooper())
    private val completed = HashSet<String>()
    private var pendingResponse: Pair<String, ByteArray>? = null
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
        runtime.lockRegistrations()
        if (!directory.exists() && !directory.mkdirs()) {
            throw IllegalStateException("Could not create AppLoopRuntime directory.")
        }
        readJsonObject(responseFile)?.let { existing ->
            RuntimeKit.validRequestId(existing.opt("id"))?.let { completed.add(it) }
        }
        val readyBytes = JSONObject().put("version", RuntimeKit.PROTOCOL_VERSION)
            .toString()
            .encodeToByteArray()
        writeAtomic(readyFile, readyBytes)
        running = true
        pollOnce()
        handler.postDelayed(pollRunnable, POLL_INTERVAL_MS)
    }

    fun stop() {
        running = false
        handler.removeCallbacks(pollRunnable)
    }

    fun pollOnce() {
        check(Looper.myLooper() == Looper.getMainLooper()) {
            "AndroidRuntimeBridge.pollOnce must run on the main thread."
        }
        flushPendingResponse()
        if (pendingResponse != null) return

        val raw = readJsonObject(requestFile) ?: return
        val id = RuntimeKit.validRequestId(raw.opt("id")) ?: return
        if (id in completed) return

        val envelope = jsonObjectToMap(raw)
        val reply = runtime.handleEnvelope(envelope) ?: return
        val encoded = mapToJsonObject(reply).toString().encodeToByteArray()
        pendingResponse = id to encoded
        flushPendingResponse()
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

    private fun jsonObjectToMap(obj: JSONObject): Map<String, Any?> {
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
        is JSONObject -> jsonObjectToMap(value)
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
