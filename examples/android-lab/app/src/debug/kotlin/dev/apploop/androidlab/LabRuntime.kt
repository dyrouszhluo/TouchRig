package dev.apploop.androidlab

import dev.apploop.runtime.RuntimeField
import dev.apploop.runtime.RuntimeKit
import dev.apploop.runtime.RuntimeLogLevel
import dev.apploop.runtime.RuntimeLoginStatus
import dev.apploop.runtime.RuntimeNetworkCompletion
import dev.apploop.runtime.RuntimeNetworkResult
import dev.apploop.runtime.RuntimeValue

private val allowedAliases = setOf("demo-a", "demo-b")
private val allowedRoutes = setOf(AppModel.ROUTE_HOME, AppModel.ROUTE_PROFILE, AppModel.ROUTE_SETTINGS)
private val allowedProfileResults = setOf(
    AppModel.PROFILE_IDLE,
    AppModel.PROFILE_SUCCESS,
    AppModel.PROFILE_TIMEOUT,
    AppModel.PROFILE_HTTP_500,
    AppModel.PROFILE_MOCK_MISS,
)
private val allowedStatuses = setOf(
    AppModel.STATUS_SIGNED_OUT,
    AppModel.STATUS_SIGNED_IN,
    AppModel.STATUS_EXPIRED,
)

/** Registers the Android Lab Debug observations, events, actions, and mocks. */
internal fun createLabRuntime(model: AppModel): RuntimeKit {
    val kit = RuntimeKit()

    kit.observeLogin(allowedAliases) {
        val status = when (model.loginStatus) {
            AppModel.STATUS_SIGNED_IN -> RuntimeLoginStatus.SIGNED_IN
            AppModel.STATUS_EXPIRED -> RuntimeLoginStatus.EXPIRED
            else -> RuntimeLoginStatus.SIGNED_OUT
        }
        status to model.alias
    }
    kit.observeRoute(allowedRoutes) { model.route }
    kit.observeStorage(
        key = "profileResult",
        field = RuntimeField.SymbolField(allowedProfileResults),
    ) { RuntimeValue.SymbolValue(model.profileResult) }

    kit.registerLog(
        event = "auth.changed",
        fields = mapOf(
            "status" to RuntimeField.SymbolField(allowedStatuses),
            "alias" to RuntimeField.SymbolField(allowedAliases),
        ),
    )
    kit.registerLog(
        event = "route.changed",
        fields = mapOf("route" to RuntimeField.SymbolField(allowedRoutes)),
    )
    kit.registerLog(
        event = "profile.fetch",
        fields = mapOf("result" to RuntimeField.SymbolField(allowedProfileResults)),
    )

    kit.registerEndpoint(
        name = "profile",
        successBody = "{\"profile\":\"ok\"}".encodeToByteArray(),
        failureBody = "{\"error\":\"server\"}".encodeToByteArray(),
    )

    model.profileFetcher = {
        val observation = kit.beginNetwork("profile")
        val response = kit.response("profile")
        val completion = when (response) {
            is RuntimeNetworkResult.Response -> RuntimeNetworkCompletion.HttpStatus(response.status)
            else -> RuntimeNetworkCompletion.TransportFailure
        }
        kit.finishNetwork(observation, completion, mockMatched = response !is RuntimeNetworkResult.Denied)
        when (response) {
            is RuntimeNetworkResult.Response -> {
                if (response.status in 200..299) AppModel.PROFILE_SUCCESS else AppModel.PROFILE_HTTP_500
            }
            is RuntimeNetworkResult.Timeout -> AppModel.PROFILE_TIMEOUT
            is RuntimeNetworkResult.Denied -> AppModel.PROFILE_MOCK_MISS
        }
    }

    model.eventSink = { event, level, fields ->
        val runtimeLevel = when (level) {
            "warning" -> RuntimeLogLevel.WARNING
            "error" -> RuntimeLogLevel.ERROR
            else -> RuntimeLogLevel.INFO
        }
        val projectedFields = fields.mapValues { RuntimeValue.SymbolValue(it.value) }
        kit.log(event, runtimeLevel, projectedFields)
    }

    kit.registerAction("login", mapOf("alias" to allowedAliases)) { args ->
        model.login(args.getValue("alias"))
    }
    kit.registerAction("switch-account", mapOf("alias" to allowedAliases)) { args ->
        model.switchAccount(args.getValue("alias"))
    }
    kit.registerAction("fetch-profile") {
        model.fetchProfile()
    }
    kit.registerAction("logout") {
        model.logout()
    }
    kit.registerAction("expire") {
        model.expire()
    }
    kit.registerAction("route", mapOf("route" to allowedRoutes)) { args ->
        model.navigate(args.getValue("route"))
    }
    kit.registerReset {
        model.reset()
    }

    return kit
}
