package dev.apploop.androidlab

/**
 * Core app state for Android Lab. Contains no debug or RuntimeKit references.
 */
class AppModel {
    companion object {
        const val STATUS_SIGNED_OUT = "signed-out"
        const val STATUS_SIGNED_IN = "signed-in"
        const val STATUS_EXPIRED = "expired"

        const val ROUTE_HOME = "home"
        const val ROUTE_PROFILE = "profile"
        const val ROUTE_SETTINGS = "settings"

        const val PROFILE_IDLE = "idle"
        const val PROFILE_SUCCESS = "success"
        const val PROFILE_TIMEOUT = "timeout"
        const val PROFILE_HTTP_500 = "http-500"
        const val PROFILE_MOCK_MISS = "mock-miss"
    }

    var loginStatus: String = STATUS_SIGNED_OUT
        private set
    var alias: String? = null
        private set
    var route: String = ROUTE_HOME
        private set
    var profileResult: String = PROFILE_IDLE
        private set

    var profileFetcher: () -> String = { PROFILE_MOCK_MISS }
    var eventSink: (event: String, level: String, fields: Map<String, String>) -> Unit = { _, _, _ -> }
    var onStateChanged: () -> Unit = {}

    fun login(accountAlias: String) {
        loginStatus = STATUS_SIGNED_IN
        alias = accountAlias
        profileResult = PROFILE_IDLE
        eventSink("auth.changed", "info", mapOf("status" to loginStatus, "alias" to accountAlias))
        onStateChanged()
    }

    fun switchAccount(accountAlias: String) = login(accountAlias)

    fun logout() {
        loginStatus = STATUS_SIGNED_OUT
        alias = null
        route = ROUTE_HOME
        profileResult = PROFILE_IDLE
        eventSink("auth.changed", "info", mapOf("status" to loginStatus))
        onStateChanged()
    }

    fun expire() {
        if (loginStatus != STATUS_SIGNED_IN) return
        loginStatus = STATUS_EXPIRED
        route = ROUTE_HOME
        profileResult = PROFILE_IDLE
        eventSink("auth.changed", "warning", mapOf("status" to loginStatus))
        onStateChanged()
    }

    fun navigate(targetRoute: String) {
        route = targetRoute
        eventSink("route.changed", "info", mapOf("route" to route))
        onStateChanged()
    }

    fun fetchProfile() {
        val result = profileFetcher()
        profileResult = result
        val level = if (result == PROFILE_SUCCESS) "info" else "warning"
        eventSink("profile.fetch", level, mapOf("result" to result))
        onStateChanged()
    }

    fun reset() {
        loginStatus = STATUS_SIGNED_OUT
        alias = null
        route = ROUTE_HOME
        profileResult = PROFILE_IDLE
        onStateChanged()
    }
}
