package dev.apploop.runtime

import java.io.BufferedReader
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketTimeoutException
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

private const val APP_ID = "dev.apploop.fixture"
private const val PID = 123
private const val SERVER_NONCE = "abcdef0123456789abcdef0123456789"
private const val SESSION_SECRET =
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

fun testRuntimeStream() {
    val dispatcher = Executors.newSingleThreadExecutor { task ->
        Thread(task, "RuntimeKit-test-main").apply { isDaemon = true }
    }
    val unstallMain = CountDownLatch(1)
    val fixtures = TestJson()
    val process = RuntimeStreamProcess()
    val hostClosed = CountDownLatch(1)
    val runtime = RuntimeKit()
    var counter = 0
    runtime.observeStorage("counter", RuntimeField.IntField) { RuntimeValue.IntValue(counter) }
    runtime.registerAction("increment") {
        counter += 1
        runtime.log("fixture")
        val trace = checkNotNull(runtime.captureTrace())
        dispatcher.execute {
            check(runtime.captureTrace() == null)
            runtime.withTrace(trace) { runtime.recordStorage("counter", RuntimeStorageObservation.SaveSucceeded) }
            runtime.log("fixture")
        }
    }
    runtime.registerLog("fixture")
    runtime.registerEndpoint("fixture", ByteArray(0))

    val loopback = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
    ServerSocket(0, 8, loopback).use { server ->
        server.soTimeout = 5_000
        RuntimeStreamClient(
            RuntimeStreamConfig(server.localPort, SESSION_SECRET), process, APP_ID, PID, runtime,
            fixtures, dispatcher::execute, hostClosed::countDown,
        ).use { client ->
            runtime.setPublishListener(client::publish)
            client.start()
            var rejectedNonce: String
            var processInstance: String
            Peer(server.accept(), fixtures).use { peer ->
                val hello = peer.read()
                rejectedNonce = field(hello, "nonce")
                processInstance = field(hello, "processInstance")
                check(RuntimeKit.validRequestId(processInstance) != null)
                peer.challenge(hello, valid = false)
                check(peer.readOrEof() == null)
            }

            val mutationId = "1".repeat(32)
            var nonce: String
            Peer(server.accept(), fixtures).use { peer ->
                val hello = peer.read()
                nonce = field(hello, "nonce")
                check(nonce != rejectedNonce)
                check(field(hello, "processInstance") == processInstance)
                peer.challenge(hello)
                peer.assertState(sequence = 1, counter = 0)

                dispatcher.submit {
                    counter = 4
                    runtime.publish()
                    counter = 8
                    runtime.publish()
                    runtime.log("fixture")
                    runtime.response("fixture")
                }.get(5, TimeUnit.SECONDS)
                peer.assertState(sequence = 2, counter = 4)
                peer.assertState(sequence = 3, counter = 8)
                peer.assertState(sequence = 4, counter = 8)
                val networkState = peer.assertState(sequence = 5, counter = 8)
                check(networkState.contains("\"misses\":1"))
                check(networkState.contains("\"event\":\"fixture\""))
                check(!networkState.contains("traceId"))

                peer.request(mutationId, "perform", mapOf("name" to "increment"))
                val result = List(5) { peer.readSkippingHeartbeats() }
                val actionState = result.single { it.contains("\"seq\":6,") }
                check(actionState.contains("\"counter\":9"))
                check(actionState.contains("\"traceId\":\"$mutationId\""))
                val reply = result.single { it.contains("\"type\":\"reply\"") }
                check(reply.contains("\"ok\":true") && reply.contains("\"traceId\":\"$mutationId\""))
                val callbackState = result.single { it.contains("\"seq\":9,") }
                check(callbackState.contains("\"event\":\"storage.save.succeeded\""))
                check(Regex("\"traceId\":\"$mutationId\"").findAll(callbackState).count() == 2)

                val blocking = CountDownLatch(1)
                dispatcher.execute {
                    blocking.countDown()
                    unstallMain.await()
                }
                check(blocking.await(5, TimeUnit.SECONDS))
                val firstTick = peer.heartbeat()
                val secondTick = peer.heartbeat()
                check(firstTick == secondTick)
                unstallMain.countDown()
                val nextTick = peer.heartbeat()
                check(nextTick > secondTick || peer.heartbeat() > secondTick)

                peer.write("x".repeat(RuntimeKit.MAX_REQUEST_BYTES + 1))
                check(peer.readOrEof() == null)
            }

            Peer(server.accept(), fixtures).use { peer ->
                val hello = peer.read()
                check(field(hello, "nonce") != nonce)
                check(field(hello, "processInstance") == processInstance)
                peer.challenge(hello)
                peer.assertState(sequence = 10, counter = 9)
                peer.request(mutationId, "perform", mapOf("name" to "increment"))
                val duplicate = peer.readSkippingHeartbeats()
                check(duplicate.contains("\"id\":\"$mutationId\""))
                check(duplicate.contains("\"code\":\"INVALID_REQUEST\""))
                peer.request("2".repeat(32), "inspect", emptyMap())
                val inspect = peer.readSkippingHeartbeats()
                check(inspect.contains("\"type\":\"reply\"") && inspect.contains("\"counter\":9"))
                peer.send(mapOf("type" to "close"))
                check(peer.readOrEof() == null)
            }
            check(hostClosed.await(5, TimeUnit.SECONDS))
            server.soTimeout = 500
            try {
                server.accept().use { error("A closed lease reconnected.") }
            } catch (_: SocketTimeoutException) {
                // An intentional host close releases the connection instead of retrying it.
            }
        }

        server.soTimeout = 5_000
        val replacement = RuntimeKit()
        replacement.observeStorage("counter", RuntimeField.IntField) { RuntimeValue.IntValue(0) }
        replacement.registerLog("replacement.ready")
        replacement.registerLog("replacement.action")
        replacement.registerAction("inspect-replacement") { replacement.log("replacement.action") }
        RuntimeStreamClient(
            RuntimeStreamConfig(server.localPort, SESSION_SECRET), process, APP_ID, PID, replacement,
            fixtures, dispatcher::execute,
        ).use { client ->
            dispatcher.submit {
                replacement.log("replacement.ready")
                replacement.setPublishListener(client::publish)
                client.start()
            }.get(5, TimeUnit.SECONDS)
            Peer(server.accept(), fixtures).use { peer ->
                val hello = peer.read()
                check(field(hello, "processInstance") == process.instance)
                peer.challenge(hello)
                val initial = peer.assertState(sequence = 11, counter = 0)
                check(initial.contains("\"sequence\":5,\"event\":\"replacement.ready\""))
                check(!initial.contains("traceId"))
                val actionId = "3".repeat(32)
                peer.request(actionId, "perform", mapOf("name" to "inspect-replacement"))
                val frames = List(3) { peer.readSkippingHeartbeats() }
                val reply = frames.single { it.contains("\"type\":\"reply\"") }
                check(reply.contains("\"sequence\":6,\"event\":\"replacement.action\""))
                check(reply.contains("\"traceId\":\"$actionId\""))
            }
        }
    }
    dispatcher.shutdownNow()
}

private class Peer(private val socket: Socket, private val json: TestJson) : AutoCloseable {
    private val reader: BufferedReader = socket.getInputStream().bufferedReader()
    private val writer = socket.getOutputStream().bufferedWriter()

    init {
        socket.soTimeout = 5_000
    }

    fun readOrEof(): String? = reader.readLine()

    fun read(): String = readOrEof() ?: error("Unexpected end of RuntimeKit stream.")

    fun readSkippingHeartbeats(): String = generateSequence(::read)
        .first { !it.contains("\"type\":\"heartbeat\"") }

    fun heartbeat(): Long = Regex("\"tick\":([0-9]+)").find(
        generateSequence(::read).first { it.contains("\"type\":\"heartbeat\"") },
    )!!.groupValues[1].toLong()

    fun write(line: String) {
        writer.write(line)
        writer.write("\n")
        writer.flush()
    }

    fun send(frame: Map<String, Any?>) = write(json.fixture(frame))

    fun request(id: String, action: String, params: Map<String, Any?>) {
        send(mapOf("type" to "request", "id" to id, "action" to action, "params" to params))
    }

    fun challenge(hello: String, valid: Boolean = true) {
        check(field(hello, "type") == "hello")
        check(field(hello, "platform") == "android")
        check(field(hello, "appId") == APP_ID)
        check(hello.contains("\"version\":1") && hello.contains("\"pid\":$PID"))
        val nonce = field(hello, "nonce")
        check(RuntimeKit.validRequestId(nonce) != null)
        val instance = field(hello, "processInstance")
        val transcript = "$nonce:$SERVER_NONCE:$instance:$PID:android:$APP_ID"
        val proof = if (valid) hmac("host:$transcript") else "0".repeat(64)
        send(mapOf("type" to "challenge", "nonce" to SERVER_NONCE, "proof" to proof))
        if (valid) {
            val auth = read()
            check(field(auth, "type") == "auth")
            check(field(auth, "proof") == hmac("app:$transcript"))
        }
    }

    fun assertState(sequence: Int, counter: Int): String = readSkippingHeartbeats().also { state ->
        check(field(state, "type") == "state")
        check(state.contains("\"seq\":$sequence,"))
        check(state.contains("\"counter\":$counter}"))
    }

    override fun close() = socket.close()
}

private fun field(frame: String, field: String): String =
    Regex("\"$field\":\"([^\"]*)\"").find(frame)?.groupValues?.get(1)
        ?: error("Missing RuntimeKit frame field $field.")

private fun hmac(message: String): String = Mac.getInstance("HmacSHA256").run {
    init(SecretKeySpec(SESSION_SECRET.toByteArray(Charsets.US_ASCII), "HmacSHA256"))
    doFinal(message.encodeToByteArray()).joinToString("") { "%02x".format(it) }
}

/** Fixture codec for exercising actual TCP framing without an Android JSON dependency. */
private class TestJson : RuntimeStreamJson {
    private val inbound = ConcurrentHashMap<String, Map<String, Any?>>()

    fun fixture(frame: Map<String, Any?>): String = encode(frame).also { inbound[it] = frame }

    override fun decode(text: String): Map<String, Any?> =
        checkNotNull(inbound.remove(text)) { "No matching RuntimeKit input fixture." }

    override fun encode(value: Map<String, Any?>): String = encodeValue(value)

    private fun encodeValue(value: Any?): String = when (value) {
        is Map<*, *> -> value.entries.joinToString(",", "{", "}") { (key, item) ->
            "${encodeValue(key)}:${encodeValue(item)}"
        }
        is Iterable<*> -> value.joinToString(",", "[", "]", transform = ::encodeValue)
        is String -> "\"$value\""
        else -> value.toString()
    }
}
