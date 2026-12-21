package dev.apploop.androidlab

import android.app.Activity
import android.content.Intent
import dev.apploop.runtime.android.AndroidRuntimeBridge

/**
 * Debug-only wiring between [AppModel], [dev.apploop.runtime.RuntimeKit], and [AndroidRuntimeBridge].
 * Excluded from release builds.
 */
object RuntimeBootstrap {
    private var bridge: AndroidRuntimeBridge? = null

    fun attach(activity: Activity, intent: Intent?, model: AppModel) {
        val kit = createLabRuntime(model)
        bridge?.stop()
        bridge = AndroidRuntimeBridge.startIfOptedIn(activity, intent, kit)
    }

    fun detach() {
        bridge?.stop()
        bridge = null
    }
}
