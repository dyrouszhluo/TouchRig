package dev.apploop.androidlab

import android.content.Context
import android.content.Intent
import dev.apploop.runtime.android.AndroidRuntimeBridge

/** Scoped to a retained model, never to a view or an Activity. Debug builds only. */
class RuntimeBootstrap {
    private var bridge: AndroidRuntimeBridge? = null

    fun attach(context: Context, intent: Intent?, model: AppModel) {
        if (!AndroidRuntimeBridge.isOptedIn(intent)) {
            detach()
            model.eventSink = { _, _, _ -> }
            model.profileFetcher = { AppModel.PROFILE_MOCK_MISS }
            return
        }
        if (bridge == null) {
            bridge = AndroidRuntimeBridge.startIfOptedIn(context, intent, createLabRuntime(model))
        }
    }

    fun detach() {
        bridge?.stop()
        bridge = null
    }
}
