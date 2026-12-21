package dev.apploop.androidlab

import android.app.Activity
import android.os.Bundle
import android.view.View
import android.widget.Button
import android.widget.TextView

class MainActivity : Activity() {
    // Retain only model-scoped objects. Views and their render callback belong to one Activity.
    private class LabSession {
        val model = AppModel()
        val runtime = RuntimeBootstrap()
    }

    private lateinit var session: LabSession
    private val model get() = session.model
    private lateinit var signedInIndicator: View
    private lateinit var statusText: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        session = lastNonConfigurationInstance as? LabSession ?: LabSession()
        setContentView(R.layout.activity_main)

        signedInIndicator = findViewById(R.id.signedInIndicator)
        statusText = findViewById(R.id.statusText)

        findViewById<Button>(R.id.loginButton).setOnClickListener {
            model.login("demo-a")
        }
        findViewById<Button>(R.id.profileButton).setOnClickListener {
            model.navigate(AppModel.ROUTE_PROFILE)
            model.fetchProfile()
        }
        findViewById<Button>(R.id.logoutButton).setOnClickListener {
            model.logout()
        }

        model.onStateChanged = ::render
        session.runtime.attach(applicationContext, intent, model)
        render()
    }

    override fun onRetainNonConfigurationInstance(): Any = session

    override fun onDestroy() {
        model.onStateChanged = {}
        if (!isChangingConfigurations) session.runtime.detach()
        super.onDestroy()
    }

    private fun render() {
        val isSignedIn = model.loginStatus == AppModel.STATUS_SIGNED_IN
        signedInIndicator.visibility = if (isSignedIn) View.VISIBLE else View.GONE
        val signIn = getString(when (model.loginStatus) {
            AppModel.STATUS_SIGNED_IN -> R.string.status_in
            AppModel.STATUS_EXPIRED -> R.string.status_expired
            else -> R.string.status_out
        })
        val account = model.alias?.let { getString(R.string.account_format, signIn, it) } ?: signIn
        val route = getString(when (model.route) {
            AppModel.ROUTE_PROFILE -> R.string.route_profile
            AppModel.ROUTE_SETTINGS -> R.string.route_settings
            else -> R.string.route_home
        })
        val outcome = getString(when (model.profileResult) {
            AppModel.PROFILE_SUCCESS -> R.string.result_success
            AppModel.PROFILE_TIMEOUT -> R.string.result_timeout
            AppModel.PROFILE_HTTP_500 -> R.string.result_http
            AppModel.PROFILE_MOCK_MISS -> R.string.result_miss
            else -> R.string.result_idle
        })
        statusText.text = getString(R.string.state_format, account, route, outcome)
    }
}
