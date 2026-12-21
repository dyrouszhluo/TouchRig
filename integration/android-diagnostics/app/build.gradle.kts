plugins {
    id("com.android.application") version "8.7.3"
}

android {
    namespace = "dev.apploop.dx"
    compileSdk = 35

    defaultConfig {
        applicationId = "dev.apploop.dx"
        minSdk = 26
        targetSdk = 35
        versionCode = 1
        versionName = "1"
    }
}
