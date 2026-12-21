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
    private var owner: Activity? = null

    fun attach(activity: Activity, intent: Intent?, model: AppModel) {
        val kit = createLabRuntime(model)
        bridge?.stop(retainStreamConfiguration = owner?.isChangingConfigurations == true)
        bridge = AndroidRuntimeBridge.startIfOptedIn(activity, intent, kit)
        owner = activity
    }

    fun detach(activity: Activity) {
        if (owner !== activity) return
        bridge?.stop(retainStreamConfiguration = activity.isChangingConfigurations)
        bridge = null
        owner = null
    }
}
