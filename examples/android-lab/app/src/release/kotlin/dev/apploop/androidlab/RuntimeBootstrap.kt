package dev.apploop.androidlab

import android.content.Context
import android.content.Intent

/**
 * Release no-op stub. No debug or RuntimeKit code is compiled into release builds.
 */
class RuntimeBootstrap {
    fun attach(context: Context, intent: Intent?, model: AppModel) = Unit
    fun detach() = Unit
}
