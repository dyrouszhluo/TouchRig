package dev.apploop.androidlab

import android.app.Activity
import android.content.Intent

/**
 * Release no-op stub. No debug or RuntimeKit code is compiled into release builds.
 */
object RuntimeBootstrap {
    fun attach(activity: Activity, intent: Intent?, model: AppModel) = Unit
    fun detach(activity: Activity) = Unit
}
