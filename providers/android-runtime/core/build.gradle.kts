plugins {
    id("org.jetbrains.kotlin.jvm")
}

java {
    sourceCompatibility = JavaVersion.VERSION_17
    targetCompatibility = JavaVersion.VERSION_17
}

kotlin {
    jvmToolchain(17)
}

tasks.register<JavaExec>("runRuntimeKitTests") {
    group = "verification"
    description = "Runs standalone RuntimeKit JVM tests using check() without JUnit."
    classpath = sourceSets["test"].runtimeClasspath
    mainClass.set("dev.apploop.runtime.RuntimeKitTestMainKt")
}
