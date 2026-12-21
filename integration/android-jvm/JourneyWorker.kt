package dev.apploop.androidlab

import groovy.json.JsonOutput
import groovy.json.JsonSlurper

/** Test-only adapter from line-delimited JSON to the Kotlin envelope handler. */
fun main() {
    val kit = createLabRuntime(AppModel())
    kit.lockRegistrations()
    val json = JsonSlurper()
    System.`in`.bufferedReader().lineSequence().forEach { line ->
        @Suppress("UNCHECKED_CAST")
        val request = json.parseText(line) as Map<String, Any?>
        println(JsonOutput.toJson(checkNotNull(kit.handleEnvelope(request))))
    }
}
