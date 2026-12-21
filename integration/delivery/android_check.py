"""Exercise APK and optional App Bundle inspection using local Android Lab outputs."""

import argparse
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from apploop.android_wire import android_env
from apploop.delivery_build import build_android
from apploop.extension_api import Fault


BUNDLE_ID = "dev.apploop.androidlab"


def run(executable, *args, env):
    result = subprocess.run(
        [executable, *args], env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"{Path(executable).name} exited with status {result.returncode}.")
    return result.stdout


def expect_rejection(source, work, profile, env, reason, code="DELIVERY_SIGNATURE"):
    try:
        build_android(source, work, profile, env)
    except Fault as error:
        if error.code != code or error.message != reason:
            raise
        return
    raise RuntimeError(f"Expected Android artifact inspection to reject the fixture. {reason}")


def check(release_apk, debug_apk, release_aab=None, bundletool=None):
    android = android_env()
    sdk = Path(android.get("ANDROID_HOME") or android["ANDROID_SDK_ROOT"])
    java_home = Path(android["JAVA_HOME"])
    build_tools = sdk / "build-tools/34.0.0"
    keytool = java_home / "bin/keytool"
    tools = {name: str(build_tools / name) for name in ("aapt2", "apksigner")}

    with tempfile.TemporaryDirectory(prefix="apploop-android-check-") as scratch:
        work = Path(scratch).resolve()
        env = {
            "PATH": os.defpath,
            "HOME": scratch,
            "TMPDIR": scratch,
            "JAVA_HOME": str(java_home),
            "ANDROID_HOME": str(sdk),
            "ANDROID_SDK_ROOT": str(sdk),
            "LC_ALL": "C",
        }
        source = work / "source"
        source.mkdir()
        unsigned = work / "unsigned.apk"
        aligned = work / "aligned.apk"
        shutil.copyfile(release_apk, unsigned)
        run(build_tools / "zipalign", "-f", "4", unsigned, aligned, env=env)

        password = work / "password"
        with os.fdopen(os.open(password, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            stream.write(secrets.token_hex(24) + "\n")
        keystore = work / "disposable.p12"
        key_args = ("-keystore", keystore, "-storepass:file", password, "-alias", "acceptance")
        run(keytool, "-genkeypair", "-storetype", "PKCS12", *key_args,
            "-keyalg", "RSA", "-keysize", "2048", "-validity", "1",
            "-dname", "CN=AppLoop Local APK Acceptance", env=env)
        certificate = run(keytool, "-exportcert", *key_args, env=env)
        fingerprint = hashlib.sha256(certificate).hexdigest()
        run(tools["apksigner"], "sign", "--ks", keystore, "--ks-key-alias", "acceptance",
            "--ks-pass", f"file:{password}", "--out", source / "release.apk", aligned, env=env)
        shutil.copyfile(debug_apk, source / "debug.apk")

        # Supply only the build output. build_android runs the real scanners and SDK tools.
        launcher = work / "fixture-gradle"
        launcher.write_text('#!/bin/sh\nexec /bin/cp "$APPLOOP_APK_INPUT" "${APPLOOP_TEST_OUTPUT:-output.apk}"\n')
        launcher.chmod(0o700)
        profile = {
            "bundleId": BUNDLE_ID,
            "gradle": str(launcher),
            "artifactKind": "apk",
            "gradleOutput": "output.apk",
            "certificateSha256": fingerprint,
            "timeout": 120,
            "tools": tools,
        }
        release_env = dict(env, APPLOOP_APK_INPUT=str(source / "release.apk"))
        artifact, verified = build_android(source, work, profile, release_env)
        if artifact != source / "output.apk" or verified != fingerprint:
            raise RuntimeError("APK inspection returned unexpected verification evidence.")

        wrong_pin = ("1" if fingerprint[0] == "0" else "0") + fingerprint[1:]
        expect_rejection(source, work, dict(profile, certificateSha256=wrong_pin), release_env,
                         "The Android signing certificate does not match the administrator pin.")
        badging = run(tools["aapt2"], "dump", "badging", source / "debug.apk", env=env)
        if b"application-debuggable" not in badging or (b"package: name='" + BUNDLE_ID.encode() + b"'") not in badging:
            raise RuntimeError("Expected the debuggable Android Lab package.")
        debug_env = dict(env, APPLOOP_APK_INPUT=str(source / "debug.apk"))
        expect_rejection(source, work, profile, debug_env,
                         "Found a known debug bridge or injection marker in the release.",
                         code="DELIVERY_DEBUG_CONTENT")

        if release_aab is not None:
            # Use a public-cert-only JKS to match the administrator's trust
            # store. The private key never leaves the temporary test directory.
            trust = work / "trust.jks"
            cert_file = work / "public.cer"
            cert_file.write_bytes(certificate)
            run(keytool, "-importcert", "-noprompt", "-alias", "acceptance",
                "-storetype", "JKS", "-keystore", trust, "-storepass:file", password,
                "-file", cert_file, env=env)
            signed = source / "release.aab"
            run(java_home / "bin/jarsigner", "-keystore", keystore, "-storepass:file",
                password, "-signedjar", signed, release_aab, "acceptance", env=env)
            programs = {key: str(java_home / "bin" / key) for key in ("keytool", "jarsigner", "java")}
            programs.update(bundletool=str(bundletool.resolve()), androidTrustStore=str(trust))
            aab = dict(profile, artifactKind="aab", gradleOutput="output.aab", tools=programs)
            aab_env = dict(env, APPLOOP_APK_INPUT=str(signed), APPLOOP_TEST_OUTPUT="output.aab")
            artifact, verified = build_android(source, work, aab, aab_env)
            if artifact != source / "output.aab" or verified != fingerprint:
                raise RuntimeError("App Bundle inspection returned unexpected evidence.")
            expect_rejection(source, work, dict(aab, certificateSha256=wrong_pin), aab_env,
                             "The Android signing certificate does not match the administrator pin.")

            # Both signers are trusted. A second signer still violates our
            # single-identity policy even if the expected pin is also present.
            extra_args = ("-keystore", keystore, "-storepass:file", password, "-alias", "second")
            run(keytool, "-genkeypair", "-storetype", "PKCS12", *extra_args,
                "-keyalg", "RSA", "-keysize", "2048", "-validity", "1",
                "-dname", "CN=AppLoop Additional Acceptance Signer", env=env)
            cert_file.write_bytes(run(keytool, "-exportcert", *extra_args, env=env))
            run(keytool, "-importcert", "-noprompt", "-alias", "second",
                "-storetype", "JKS", "-keystore", trust, "-storepass:file", password,
                "-file", cert_file, env=env)
            multiple = source / "multiple.aab"
            run(java_home / "bin/jarsigner", "-keystore", keystore, "-storepass:file",
                password, "-signedjar", multiple, signed, "second", env=env)
            expect_rejection(source, work, aab, dict(aab_env, APPLOOP_APK_INPUT=str(multiple)),
                             "Expected one Android App Bundle signer.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-apk", type=Path, required=True, help="Unsigned Android Lab release APK")
    parser.add_argument("--debug-apk", type=Path, required=True, help="Signed Android Lab debug APK")
    parser.add_argument("--release-aab", type=Path, help="Unsigned Android Lab release App Bundle")
    parser.add_argument("--bundletool", type=Path, help="Trusted standalone bundletool JAR")
    args = parser.parse_args()
    if bool(args.release_aab) != bool(args.bundletool):
        parser.error("Supply --release-aab and --bundletool together.")
    try:
        check(args.release_apk, args.debug_apk, args.release_aab, args.bundletool)
    except (Fault, KeyError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"Android artifact acceptance failed: {error}\n")
    print("Android APK inspection passed 3 checks (1 accepted, 2 rejected).")
    if args.release_aab:
        print("Android App Bundle inspection passed 3 checks (1 accepted, 2 rejected).")


if __name__ == "__main__":
    main()
