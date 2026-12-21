#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"

if [[ -z "${GRADLE_HOME:-}" || ! -d "$GRADLE_HOME/lib" ]]; then
  echo "Set GRADLE_HOME to an installed Gradle 8.11.1 distribution." >&2
  exit 2
fi
java=java
if [[ -n "${JAVA_HOME:-}" ]]; then
  java="$JAVA_HOME/bin/java"
fi

build="$(mktemp -d)"
trap 'rm -rf "$build"' EXIT
dependencies=("$GRADLE_HOME"/lib/kotlin-stdlib-*.jar "$GRADLE_HOME"/lib/groovy-[0-9]*.jar "$GRADLE_HOME"/lib/groovy-json-*.jar)
classpath="$(IFS=:; echo "${dependencies[*]}")"
lab=examples/android-lab/app/src
"$java" -cp "$GRADLE_HOME/lib/*" org.jetbrains.kotlin.cli.jvm.K2JVMCompiler \
  -jvm-target 17 -no-stdlib -no-reflect -classpath "$classpath" -d "$build/worker.jar" \
  providers/android-runtime/core/src/main/kotlin/dev/apploop/runtime/RuntimeKit.kt \
  "$lab/main/kotlin/dev/apploop/androidlab/AppModel.kt" \
  "$lab/debug/kotlin/dev/apploop/androidlab/LabRuntime.kt" \
  integration/android-jvm/JourneyWorker.kt

PYTHONOPTIMIZE=0 PYTHONPATH="$root" python3 integration/android-jvm/check.py \
  "$java" -cp "$build/worker.jar:$classpath" dev.apploop.androidlab.JourneyWorkerKt
