"""Build, sign, and verify the bundled Android Lab Release AAB offline."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from apploop.android_wire import android_env
from apploop.delivery_build import build_android
from apploop.delivery_support import git
from apploop.extension_api import Fault
from apploop.package_files import _copy_filtered_tree


PROJECT = Path("examples/android-lab")
OUTPUT = PROJECT / "app/build/outputs/bundle/release/app-release.aab"
KEY_ALIAS = "apploop-integration"
SIGNING_CONFIG = """
android {
    val integration = signingConfigs.create("integration") {
        val password = file(System.getenv("APPLOOP_TEST_PASSWORD_FILE")).readText().trim()
        storeFile = file(System.getenv("APPLOOP_TEST_KEYSTORE"))
        storePassword = password
        keyAlias = "apploop-integration"
        keyPassword = password
    }
    buildTypes.getByName("release").signingConfig = integration
}
"""


def run(executable, *args, env):
    result = subprocess.run(
        [executable, *args], env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"{Path(executable).name} exited with status {result.returncode}.")
    return result.stdout


def copy_project(source):
    # Use the same bundled inputs for a worktree and a verified portable ZIP.
    roots = (PROJECT, Path("providers/android-runtime"))
    if (ROOT / ".git").exists():
        tracked = git(ROOT, "ls-files", "-z", "--", *(path.as_posix() for path in roots))
        for filename in filter(None, tracked.split(b"\0")):
            relative = Path(os.fsdecode(filename))
            original = ROOT / relative
            if original.resolve() != original or not original.is_file():
                raise RuntimeError("Expected a regular bundled Android Lab source file.")
            destination = source / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, destination)
    else:
        for relative in roots:
            original = ROOT / relative
            if original.resolve() != original or not original.is_dir():
                raise RuntimeError("Expected a bundled Android Lab source directory.")
            (source / relative).mkdir(parents=True)
            _copy_filtered_tree(original, source / relative)
    if not (source / PROJECT / "app/build.gradle.kts").is_file():
        raise RuntimeError("Missing Android Lab build script.")
    with (source / PROJECT / "app/build.gradle.kts").open("a", encoding="utf-8") as script:
        script.write(SIGNING_CONFIG)
    with (source / PROJECT / "gradle.properties").open("a", encoding="utf-8") as properties:
        properties.write("\nandroid.builder.sdkDownload=false\n")


def seed_gradle_home(cache_home, gradle_home):
    dependencies = Path("caches/modules-2")
    if not (cache_home / dependencies).is_dir():
        raise RuntimeError("The selected Gradle home needs a populated dependency cache.")
    shutil.copytree(cache_home / dependencies, gradle_home / dependencies,
                    ignore=shutil.ignore_patterns("*.lock", "gc.properties"))
    # Keep the repository identity used to populate AppLoop's offline cache.
    mirror = Path("init.d/apploop-google.gradle")
    if (cache_home / mirror).is_file():
        (gradle_home / mirror.parent).mkdir()
        shutil.copyfile(cache_home / mirror, gradle_home / mirror)


def create_signing_files(work, keytool, env):
    password = work / "password"
    with os.fdopen(os.open(password, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        stream.write(secrets.token_hex(24) + "\n")
    keystore = work / "disposable.p12"
    key_args = ("-keystore", keystore, "-storepass:file", password, "-alias", KEY_ALIAS)
    run(keytool, "-genkeypair", "-storetype", "PKCS12", *key_args, "-keyalg", "RSA",
        "-keysize", "2048", "-validity", "1", "-dname", "CN=AppLoop Local Gradle Release", env=env)
    certificate = run(keytool, "-exportcert", *key_args, env=env)
    cert_file = work / "public.cer"
    cert_file.write_bytes(certificate)
    trust = work / "trust.jks"
    run(keytool, "-importcert", "-noprompt", "-alias", KEY_ALIAS, "-storetype", "JKS",
        "-keystore", trust, "-storepass:file", password, "-file", cert_file, env=env)
    env.update(APPLOOP_TEST_PASSWORD_FILE=str(password), APPLOOP_TEST_KEYSTORE=str(keystore))
    return trust, hashlib.sha256(certificate).hexdigest()


def check(bundletool):
    toolchain = android_env()
    sdk_home = toolchain.get("ANDROID_HOME") or toolchain.get("ANDROID_SDK_ROOT")
    if not sdk_home:
        raise RuntimeError("Select a local Android SDK or the scoped AppLoop toolchain.")
    sdk = Path(sdk_home).expanduser().resolve()
    java_home = Path(toolchain["JAVA_HOME"]).expanduser().resolve()
    gradle = Path(toolchain["GRADLE_HOME"]).expanduser().resolve() / "bin/gradle"
    cache_home = Path(toolchain["GRADLE_USER_HOME"]).expanduser().resolve()
    if not ((sdk / "platforms/android-35/android.jar").is_file()
            and (sdk / "build-tools/34.0.0/aapt2").is_file()):
        raise RuntimeError("The SDK needs platform 35 and build-tools 34.0.0.")
    if not re.search(r'^JAVA_VERSION="17(?:[.+-][^"]*)?"$', (java_home / "release").read_text(),
                     re.MULTILINE):
        raise RuntimeError("The selected Java home must contain JDK 17.")
    if not bundletool.is_file():
        raise RuntimeError("Supply an existing standalone bundletool JAR.")

    with tempfile.TemporaryDirectory(prefix="apploop-gradle-release-") as scratch:
        work = Path(scratch).resolve()
        source = work / "source"
        gradle_home = work / "gradle"
        env = {
            "PATH": os.defpath,
            "HOME": str(work),
            "TMPDIR": str(work),
            "JAVA_HOME": str(java_home),
            "ANDROID_HOME": str(sdk),
            "ANDROID_SDK_ROOT": str(sdk),
            "ANDROID_USER_HOME": str(work / "android"),
            "GRADLE_USER_HOME": str(gradle_home),
            "LC_ALL": "C",
        }
        seed_gradle_home(cache_home, gradle_home)
        if b"Gradle 8.11.1" not in run(gradle, "--offline", "--version", env=env).splitlines():
            raise RuntimeError("The selected Gradle installation must be version 8.11.1.")
        copy_project(source)
        tools = {name: str(java_home / "bin" / name) for name in ("java", "keytool", "jarsigner")}
        trust, fingerprint = create_signing_files(work, tools["keytool"], env)
        tools.update(bundletool=str(bundletool), androidTrustStore=str(trust))
        profile = {
            "bundleId": "dev.apploop.androidlab",
            "gradle": str(gradle),
            "gradleProject": PROJECT.as_posix(),
            "gradleOutput": OUTPUT.as_posix(),
            "artifactKind": "aab",
            "certificateSha256": fingerprint,
            "timeout": 300,
            "tools": tools,
        }
        artifact, verified = build_android(source, work, profile, env)
        if artifact != source / OUTPUT or verified != fingerprint:
            raise RuntimeError("Gradle Release returned unexpected verification evidence.")
        return artifact.stat().st_size, verified


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundletool", type=Path, required=True, help="Trusted standalone bundletool JAR")
    args = parser.parse_args()
    try:
        size, fingerprint = check(args.bundletool.resolve())
    except KeyError as error:
        parser.exit(1, f"Select a local toolchain or set {error.args[0]}.\n")
    except Fault as error:
        parser.exit(1, f"Android Gradle Release check failed ({error.code}): {error.message}\n")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"Android Gradle Release check failed: {error}\n")
    print(f"Android Lab Release AAB built offline, signed, and verified ({size} bytes).")
    print(f"Disposable signing certificate SHA-256: {fingerprint}")


if __name__ == "__main__":
    main()
