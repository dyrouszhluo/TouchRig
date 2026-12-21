package dev.apploop.runtime.android

import android.os.Debug
import android.os.SystemClock
import java.io.FileInputStream
import java.io.IOException

/** Process-lifetime sampling, started at opted-in Debug runtime initialization. */
internal class DebuggerEvidence {
    private var lastSampleAt = SystemClock.elapsedRealtime()
    private var incomplete = false
    private var observed = false

    init {
        Thread({
            while (true) {
                sample()
                Thread.sleep(250)
            }
        }, "AppLoopRuntime-debugger").apply {
            isDaemon = true
            start()
        }
    }

    /** Called only on background threads, including on receipt of a review probe. */
    @Synchronized
    fun sample(): String {
        val now = SystemClock.elapsedRealtime()
        if (now - lastSampleAt > 1500) incomplete = true
        lastSampleAt = now

        if (!observed) {
            val jdwp = Debug.isDebuggerConnected() || Debug.waitingForDebugger()
            val tracer = nativeTracerPresent()
            if (tracer == null) incomplete = true
            observed = jdwp || tracer == true
        }
        return when {
            observed -> "observed"
            incomplete -> "unavailable"
            else -> "detached"
        }
    }

    private fun nativeTracerPresent(): Boolean? {
        return try {
            // TracerPid appears in the fixed status header. Bound the read and keep only a boolean.
            val buffer = ByteArray(1024)
            val size = FileInputStream("/proc/self/status").use { it.read(buffer) }
            if (size <= 0) return null
            val field = Regex("(?:^|\\n)TracerPid:[ \\t]+([0-9]{1,10})\\n")
            field.find(buffer.decodeToString(endIndex = size))?.groupValues?.get(1)?.toIntOrNull()?.let { it != 0 }
        } catch (_: IOException) {
            null
        } catch (_: SecurityException) {
            null
        }
    }
}
