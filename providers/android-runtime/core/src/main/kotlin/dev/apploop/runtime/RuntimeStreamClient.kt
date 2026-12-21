package dev.apploop.runtime

import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.Closeable
import java.io.IOException
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.Socket
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.concurrent.Semaphore
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.locks.ReentrantLock
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec
import kotlin.concurrent.withLock

private const val MAX_FRAME_BYTES = 262_144
private const val MAX_QUEUED_STATES = 32
private const val MAX_PENDING_REQUESTS = 16
private const val HEARTBEAT_NANOS = 1_000_000_000L
private const val HANDSHAKE_TIMEOUT_MS = 10_000
private val HEX = "0123456789abcdef"
private val RANDOM = SecureRandom()

private fun ByteArray.lowerHex(): String = buildString(size * 2) {
    for (byte in this@lowerHex) {
        val value = byte.toInt() and 0xff
        append(HEX[value shr 4])
        append(HEX[value and 0xf])
    }
}

private fun randomId() = ByteArray(16).also(RANDOM::nextBytes).lowerHex()
private fun String.isLowerHex(length: Int) = this.length == length && all { it in HEX }

/** One endpoint provisioned by the Debug host. */
class RuntimeStreamConfig(val port: Int, private val key: String) {
    init {
        require(port in 1..65_535 && key.isLowerHex(64))
    }

    internal fun proof(role: String, transcript: String): String {
        val hmac = Mac.getInstance("HmacSHA256")
        hmac.init(SecretKeySpec(key.toByteArray(Charsets.US_ASCII), "HmacSHA256"))
        return hmac.doFinal("$role:$transcript".encodeToByteArray()).lowerHex()
    }
}

/** Kept by the platform bridge for the lifetime of the SDK process. */
class RuntimeStreamProcess {
    val instance = randomId()
    internal val sequence = AtomicLong()
    internal val logSequence = AtomicInteger()
    internal val mainTick = AtomicLong()
    internal val pingPending = AtomicBoolean()

    // The platform dispatches both transports on the same owning thread.
    private val mutationIds = HashSet<String>()

    fun recordMutation(id: String): Boolean = mutationIds.add(id)
    fun hasMutation(id: String): Boolean = id in mutationIds
}

interface RuntimeStreamJson {
    fun decode(text: String): Map<String, Any?>
    fun encode(value: Map<String, Any?>): String
}

/**
 * Android's outbound Debug stream. Socket reads, serialized writes and reconnects run off the
 * owning thread. The platform dispatches observations and actions to the RuntimeKit owning thread.
 */
class RuntimeStreamClient(
    private val config: RuntimeStreamConfig,
    private val process: RuntimeStreamProcess,
    private val appId: String,
    private val pid: Int,
    private val runtime: RuntimeKit,
    private val json: RuntimeStreamJson,
    private val dispatch: (Runnable) -> Unit,
    private val onHostClose: () -> Unit = {},
    private val probeDebugger: (() -> String)? = null,
) : Closeable {
    private val lifecycle = ReentrantLock()

    @Volatile private var closed = false
    @Volatile private var connection: Connection? = null

    private val worker = Thread(::reconnect, "AppLoopRuntime-reader").apply { isDaemon = true }

    /** Bind the kit to the process and start its stream. Call on the RuntimeKit owning thread. */
    fun start() {
        runtime.useLogSequence(process.logSequence)
        worker.start()
    }

    override fun close() {
        val active = lifecycle.withLock {
            closed = true
            connection
        }
        active?.close()
        worker.interrupt()
    }

    /** Called on the RuntimeKit owning thread for each registered or app-owned change. */
    fun publish() {
        val active = connection ?: return
        if (!active.acceptsStates) return
        try {
            active.enqueueState(encodeState())
        } catch (_: Exception) {
            // A failed observation is skipped. A subsequent observation receives a new sequence.
        }
    }

    private fun encodeState(): ByteArray {
        val sequence = process.sequence.incrementAndGet()
        return encode(
            mapOf("type" to "state", "seq" to sequence, "snapshot" to runtime.snapshot()),
        )
    }

    private fun reconnect() {
        var backoff = 100L
        while (!closed) {
            val active = Connection()
            lifecycle.withLock {
                if (closed) {
                    active.close()
                    return
                }
                connection = active
            }
            try {
                active.run()
            } catch (_: Exception) {
                // Socket loss, malformed frames and failed authentication all close the attempt.
            } finally {
                active.close()
                lifecycle.withLock { connection = null }
            }
            if (closed) return
            if (active.sentInitialState) backoff = 100
            try {
                Thread.sleep(backoff)
            } catch (_: InterruptedException) {
                return
            }
            backoff = (backoff * 2).coerceAtMost(2_000)
        }
    }

    private fun encode(frame: Map<String, Any?>): ByteArray {
        val bytes = json.encode(frame).encodeToByteArray()
        if (bytes.size > MAX_FRAME_BYTES || bytes.any { it == 10.toByte() || it == 13.toByte() }) {
            throw IOException("Invalid RuntimeKit frame.")
        }
        return bytes
    }

    private fun readFrame(input: BufferedInputStream, limit: Int): Map<String, Any?> {
        val line = ByteArrayOutputStream()
        while (true) {
            val byte = input.read()
            if (byte < 0 || byte == 13 || (byte != 10 && line.size() >= limit)) {
                throw IOException("Invalid RuntimeKit frame.")
            }
            if (byte == 10) break
            line.write(byte)
        }
        return json.decode(line.toByteArray().decodeToString(throwOnInvalidSequence = true))
    }

    private fun writeFrame(output: OutputStream, bytes: ByteArray) {
        output.write(bytes)
        output.write(10)
        output.flush()
    }

    private inner class Connection : Closeable {
        private val socket = Socket(Proxy.NO_PROXY)
        private val lock = ReentrantLock()
        private val ready = lock.newCondition()
        private val states = ArrayDeque<ByteArray>()
        private val replies = ArrayDeque<ByteArray>()
        private val requestSlots = Semaphore(MAX_PENDING_REQUESTS)
        private var initial: ByteArray? = null
        private var debuggerReply: ByteArray? = null

        @Volatile private var stopped = false
        @Volatile var acceptsStates = false
            private set
        @Volatile var sentInitialState = false
            private set

        override fun close() {
            lock.withLock {
                if (stopped) return
                stopped = true
                acceptsStates = false
                initial = null
                debuggerReply = null
                states.clear()
                replies.clear()
                ready.signal()
            }
            try {
                socket.close()
            } catch (_: IOException) {
                // A closing socket is already unusable.
            }
        }

        fun run() {
            val loopback = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
            socket.connect(InetSocketAddress(loopback, config.port), 1_000)
            socket.tcpNoDelay = true
            socket.soTimeout = HANDSHAKE_TIMEOUT_MS
            val input = BufferedInputStream(socket.getInputStream())
            val output = socket.getOutputStream()
            authenticate(input, output)
            socket.soTimeout = 0

            dispatch(Runnable {
                if (stopped) return@Runnable
                try {
                    val bytes = encodeState()
                    lock.withLock {
                        if (!stopped) {
                            initial = bytes
                            acceptsStates = true
                            ready.signal()
                        }
                    }
                } catch (_: Exception) {
                    close()
                }
            })
            Thread({ writeFrames(output) }, "AppLoopRuntime-writer").apply {
                isDaemon = true
                start()
            }
            while (!stopped) {
                val frame = readFrame(input, RuntimeKit.MAX_REQUEST_BYTES)
                if (frame == mapOf("type" to "close")) {
                    lifecycle.withLock { closed = true }
                    close()
                    dispatch(Runnable(onHostClose))
                    return
                }
                if (frame["type"] == "androidDebuggerProbe") acceptDebuggerProbe(frame)
                else acceptRequest(frame)
            }
        }

        private fun authenticate(input: BufferedInputStream, output: OutputStream) {
            val nonce = randomId()
            writeFrame(
                output,
                encode(
                    mapOf(
                        "type" to "hello",
                        "version" to RuntimeKit.PROTOCOL_VERSION,
                        "platform" to "android",
                        "appId" to appId,
                        "pid" to pid,
                        "processInstance" to process.instance,
                        "nonce" to nonce,
                    ),
                ),
            )
            val challenge = readFrame(input, RuntimeKit.MAX_REQUEST_BYTES)
            val serverNonce = challenge["nonce"] as? String
            val hostProof = challenge["proof"] as? String
            if (challenge.keys != setOf("type", "nonce", "proof") || challenge["type"] != "challenge" ||
                serverNonce == null || !serverNonce.isLowerHex(32) ||
                hostProof == null || !hostProof.isLowerHex(64)
            ) {
                throw IOException("Invalid RuntimeKit challenge.")
            }
            val transcript = "$nonce:$serverNonce:${process.instance}:$pid:android:$appId"
            val expected = config.proof("host", transcript)
            if (!MessageDigest.isEqual(expected.encodeToByteArray(), hostProof.encodeToByteArray())) {
                throw IOException("RuntimeKit authentication failed.")
            }
            writeFrame(output, encode(mapOf("type" to "auth", "proof" to config.proof("app", transcript))))
        }

        fun enqueueState(bytes: ByteArray) {
            lock.withLock {
                if (stopped) return
                if (states.size == MAX_QUEUED_STATES) states.removeFirst()
                states.addLast(bytes)
                ready.signal()
            }
        }

        private fun acceptRequest(frame: Map<String, Any?>) {
            val id = RuntimeKit.validRequestId(frame["id"])
            if (frame["type"] != "request" || id == null || !requestSlots.tryAcquire()) {
                throw IOException("Invalid RuntimeKit request.")
            }
            val envelope = frame - "type"
            dispatch(Runnable {
                if (stopped) return@Runnable
                val action = envelope["action"]
                val mutation = action == "perform" || action == "mock" || action == "reset"
                val bytes = try {
                    if (mutation && !process.recordMutation(id)) {
                        encodeError(id, "INVALID_REQUEST")
                    } else {
                        val reply = checkNotNull(runtime.handleAuthenticatedStreamEnvelope(envelope))
                        if (reply["ok"] == true) {
                            encode(reply + ("type" to "reply"))
                        } else {
                            val error = reply["error"] as? Map<*, *>
                            encodeError(id, error?.get("code") as? String ?: "ACTION_FAILED")
                        }
                    }
                } catch (_: Exception) {
                    encodeError(id, "ACTION_FAILED")
                }
                lock.withLock {
                    if (!stopped) {
                        replies.addLast(bytes)
                        ready.signal()
                    }
                }
            })
        }

        private fun acceptDebuggerProbe(frame: Map<String, Any?>) {
            val probe = probeDebugger ?: throw IOException("Debugger probing is unavailable.")
            val id = RuntimeKit.validRequestId(frame["id"])
            if (frame.keys != setOf("type", "id") || id == null) {
                throw IOException("Invalid debugger probe.")
            }
            val bytes = encode(mapOf("type" to "androidDebuggerSample", "id" to id, "state" to probe()))
            lock.withLock {
                if (stopped) return
                if (debuggerReply != null) throw IOException("A debugger sample is pending.")
                debuggerReply = bytes
                ready.signal()
            }
        }

        private fun encodeError(id: String, code: String) = encode(
            mapOf("type" to "reply", "id" to id, "ok" to false, "error" to mapOf("code" to code)),
        )

        private fun writeFrames(output: OutputStream) {
            try {
                val first = lock.withLock {
                    var remaining = HANDSHAKE_TIMEOUT_MS * 1_000_000L
                    while (!stopped && initial == null && remaining > 0) {
                        remaining = ready.awaitNanos(remaining)
                    }
                    initial.also { initial = null }
                } ?: return
                writeFrame(output, first)
                sentInitialState = true
                var nextHeartbeat = System.nanoTime() + HEARTBEAT_NANOS
                while (!stopped) {
                    val remaining = nextHeartbeat - System.nanoTime()
                    if (remaining <= 0) {
                        sendHeartbeat(output)
                        nextHeartbeat = System.nanoTime() + HEARTBEAT_NANOS
                        continue
                    }
                    val (reply, bytes) = lock.withLock {
                        if (!stopped && debuggerReply == null && replies.isEmpty() && states.isEmpty()) {
                            ready.awaitNanos(remaining)
                        }
                        when {
                            debuggerReply != null -> false to debuggerReply.also { debuggerReply = null }
                            replies.isNotEmpty() -> true to replies.removeFirst()
                            else -> false to states.removeFirstOrNull()
                        }
                    }
                    if (bytes != null) {
                        writeFrame(output, bytes)
                        if (reply) requestSlots.release()
                    }
                }
            } catch (_: Exception) {
                // Closing the connection wakes the reader, which starts the bounded reconnect.
            } finally {
                close()
            }
        }

        private fun sendHeartbeat(output: OutputStream) {
            if (process.pingPending.compareAndSet(false, true)) {
                dispatch(Runnable {
                    process.mainTick.incrementAndGet()
                    process.pingPending.set(false)
                })
            }
            writeFrame(output, encode(mapOf("type" to "heartbeat", "tick" to process.mainTick.get())))
        }
    }
}
