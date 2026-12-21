"""Release builds and signed-artifact verification."""

import datetime
import os
import plistlib
import re
import shutil
import stat
import zipfile
from pathlib import Path

from .delivery_support import (
    DIGEST, LABEL, adapter_command, checked_path, command, decode, fail, file_sha,
)

_BRIDGES = re.compile(
    # Match complete names: a product may legitimately be named, for example,
    # AppLoopPencilPad. Known exported symbols and environment switches remain
    # explicit so their suffixes cannot hide a bridge.
    rb"apploop(?:uibridge|camera|pencil|runtime|gatt|capturekit|bridge|probe|debug)(?![a-z0-9_])"
    rb"|apploop(?:runtimekit|runtimebridge|debugbridge|preview(?:data|limit|matches))(?![a-z0-9_])"
    rb"|apploop(?:pencilbootstrap|pencilpoint|startpencil|uibridgeinit|gatt(?:peripheral|characteristicsnapshot|error|event|observer|response|snapshot|state))"
    rb"|\$s(?:13applooppencil|13apploopcamera|14apploopruntime|11apploopgatt|17apploopcapturekit|15apploopuibridge|13apploopbridge|12apploopprobe|12apploopdebug)"
    rb"|apploop[-_]ui[.]|apploop[-_]camera[-_]probe"
    rb"|dyld_insert_libraries|simctl_child_apploop|apploop_(?:runtime|simulator_bridge)"
    rb"|apploop_(?:pencil|camera|gatt|audio|ui|private_media|target_bundle|capture_recording"
    rb"|(?:preview|stream|xcui)_(?:port|token))(?![a-z0-9])"
    rb"|dev[./]apploop[./]runtime[./]", re.I,
)
_SECRETS = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    # Provider prefixes have a defined case. Swift symbols include e.g.
    # "gHr_", which is unrelated to the lower-case credential prefix.
    rb"|(?-i:gh[pousr]_|github_pat_|xox[baprs]-|AIza|AKIA|ASIA)[A-Za-z0-9_/-]{16,}"
    rb"|(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)\s*[:=]\s*['\"][^'\"]{10,}['\"]",
    re.I,
)
_SECRET_FILE = re.compile(
    r"(?:^|/)(?:\.env(?:\.[^/]*)?|credentials\.json|id_(?:ed25519|rsa|ecdsa))$"
    r"|\.(?:p12|pfx|jks|keystore|p8|pem)$", re.I,
)
_DANGEROUS_ENTITLEMENTS = (
    "get-task-allow", "com.apple.security.get-task-allow",
    "com.apple.security.cs.allow-dyld-environment-variables",
    "com.apple.security.cs.disable-library-validation", "com.apple.security.cs.allow-unsigned-executable-memory",
)
_MAX_BYTES = 8 * 1024 ** 3


def scan_stream(source):
    total, tail = 0, b""
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        total += len(chunk)
        sample = tail + chunk
        # A match at the end may be the beginning of a longer product name in
        # the next chunk. Recheck it with the overlap or at EOF.
        _scan_bridges(sample, final=False)
        if _SECRETS.search(sample) or _SECRETS.search(sample.replace(b"\0", b"")):
            fail("DELIVERY_SECRET_CONTENT", "Found possible credential material in the release.")
        tail = sample[-2048:]
    _scan_bridges(tail, final=True)
    return total


def _scan_bridges(sample, final):
    for data in (sample, sample.replace(b"\0", b"")):
        for match in _BRIDGES.finditer(data):
            if final or match.end() < len(data):
                fail("DELIVERY_DEBUG_CONTENT", "Found a known debug bridge or injection marker in the release.")


def scan_name(name):
    if _BRIDGES.search(os.fsencode(name)) or re.search(r"(?:\.dSYM|\.xctest)(?:/|$)", name, re.I):
        fail("DELIVERY_DEBUG_CONTENT", "Found a known debug bundle or bridge in the release.")
    if _SECRET_FILE.search(name):
        fail("DELIVERY_SECRET_CONTENT", "Found a credential-bearing file type in the release.")


def scan_directory(root):
    total = 0
    for parent, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(parent) / name
            info = path.lstat()
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                fail("DELIVERY_ARTIFACT", "Release application contains an unsupported filesystem entry.")
            scan_name(path.relative_to(root).as_posix())
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
                if total > _MAX_BYTES:
                    fail("DELIVERY_ARTIFACT", "Release application exceeded its inspection size limit.")
                with path.open("rb") as source:
                    scan_stream(source)


def scan_zip(path, extract=None):
    """Inspect all ZIP entries before handing the payload to native verifiers."""
    try:
        with zipfile.ZipFile(path) as archive:
            names, total = set(), 0
            entries = archive.infolist()
            if not entries or len(entries) > 100000:
                fail("DELIVERY_ARTIFACT", "Invalid number of release ZIP entries.")
            for entry in entries:
                relative = checked_path(entry.orig_filename)
                key = relative.as_posix().casefold()
                if key in names:
                    fail("DELIVERY_ARTIFACT", "Release ZIP contains duplicate entries.")
                names.add(key)
                total += entry.file_size
                mode = entry.external_attr >> 16
                kind = stat.S_IFMT(mode)
                if (total > _MAX_BYTES or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                        or entry.flag_bits & 1):
                    fail("DELIVERY_ARTIFACT", "Release ZIP contains an unsupported entry.")
                scan_name(relative.as_posix())
                if entry.is_dir():
                    if extract is not None:
                        extract.joinpath(*relative.parts).mkdir(parents=True, exist_ok=True)
                    continue
                with archive.open(entry) as source:
                    scan_stream(source)
                if extract is not None:
                    target = extract.joinpath(*relative.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(entry) as source, target.open("xb") as out:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            out.write(chunk)
                    target.chmod(mode & 0o777 or 0o600)
            return names
    except (zipfile.BadZipFile, ValueError, RuntimeError, NotImplementedError, OSError):
        fail("DELIVERY_ARTIFACT", "Release file is not a readable and supported ZIP archive.")


def _one(parent, pattern):
    paths = sorted(parent.glob(pattern))
    if len(paths) != 1 or paths[0].is_symlink():
        fail("DELIVERY_ARTIFACT", "Expected exactly one release output of the configured type.")
    return paths[0]


def _plist(data):
    try:
        value = plistlib.loads(data)
    except (ValueError, OverflowError, TypeError, plistlib.InvalidFileException):
        fail("DELIVERY_SIGNATURE", "Release signing metadata is invalid.")
    if not isinstance(value, dict):
        fail("DELIVERY_SIGNATURE", "Expected a dictionary in release signing metadata.")
    return value


def _identity(profile):
    team, expected = profile.get("teamId"), profile.get("certificateSha256")
    if (not isinstance(team, str) or not re.fullmatch(r"[A-Z0-9]{10}", team)
            or not isinstance(expected, str) or not DIGEST.fullmatch(expected)):
        fail("DELIVERY_CONFIG", "Administrator distribution team and certificate fingerprint are required.", 2)
    return team, expected


def _ios_bundle(app, profile, work, env):
    team, expected = _identity(profile)
    _ios_run(work, env, "/usr/bin/codesign", "--verify", "--deep", "--strict", str(app))
    for bundle in [app, *sorted(app.rglob("*.appex")), *sorted(app.rglob("*.app"))]:
        info = _plist((bundle / "Info.plist").read_bytes())
        identifier = info.get("CFBundleIdentifier")
        if (not isinstance(identifier, str) or not LABEL.fullmatch(identifier)
                or (bundle == app and identifier != profile["bundleId"])):
            fail("DELIVERY_SIGNATURE", "The application bundle ID does not match the approved profile.")
        if info.get("CFBundleSupportedPlatforms") != ["iPhoneOS"]:
            fail("DELIVERY_SIGNATURE", "Expected an iOS device bundle.")
        executable = info.get("CFBundleExecutable")
        if not isinstance(executable, str) or not LABEL.fullmatch(executable) or not (bundle / executable).is_file():
            fail("DELIVERY_SIGNATURE", "iOS bundle executable is missing.")
        entitlements = _plist(_ios_run(
            work, env, "/usr/bin/codesign", "-d", "--entitlements", ":-", str(bundle), limit=262144,
        ))
        if (any(entitlements.get(key) for key in _DANGEROUS_ENTITLEMENTS)
                or entitlements.get("aps-environment") == "development"
                or entitlements.get("com.apple.developer.team-identifier") != team
                or entitlements.get("application-identifier") != f"{team}.{identifier}"):
            fail("DELIVERY_SIGNATURE", "The application has development entitlements or an unexpected team.")
        cert_prefix = work / "signing-cert"
        _ios_run(work, env, "/usr/bin/codesign", "-d", f"--extract-certificates={cert_prefix}", str(bundle))
        cert = work / "signing-cert0"
        if not cert.is_file() or file_sha(cert) != expected:
            fail("DELIVERY_SIGNATURE", "The distribution certificate does not match the administrator pin.")
        for certificate in work.glob("signing-cert*"):
            certificate.unlink()

        provision_path = bundle / "embedded.mobileprovision"
        if not provision_path.is_file():
            fail("DELIVERY_SIGNATURE", "Expected an embedded App Store provisioning profile.")
        provision = _plist(_ios_run(work, env, "/usr/bin/security", "cms", "-D", "-i",
                                    str(provision_path), limit=2 * 1024 * 1024))
        profile_entitlements = provision.get("Entitlements") or {}
        expiry = provision.get("ExpirationDate")
        if (provision.get("TeamIdentifier") != [team] or provision.get("ProvisionedDevices")
                or provision.get("ProvisionsAllDevices") or not isinstance(expiry, datetime.datetime)
                or expiry <= datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=expiry.tzinfo)
                or not isinstance(profile_entitlements, dict)
                or any(profile_entitlements.get(key) for key in _DANGEROUS_ENTITLEMENTS)
                or profile_entitlements.get("aps-environment") == "development"
                or profile_entitlements.get("application-identifier") != f"{team}.{identifier}"):
            fail("DELIVERY_SIGNATURE", "Expected a current App Store provisioning profile for the approved app.")
    return expected


def _ios_run(work, env, executable, *args, limit=0):
    return command([executable, *args], work, 120, "DELIVERY_SIGNATURE", env=env, limit=limit)


def build_ios(source, work, profile, env):
    team, _ = _identity(profile)
    project = checked_path(profile.get("xcodeProject"))
    scheme = profile.get("scheme")
    certificate = profile.get("xcodeSigningCertificate")
    provisions = profile.get("provisioningProfiles")
    if (project.suffix not in (".xcodeproj", ".xcworkspace") or not (source / project).is_dir()
            or not isinstance(scheme, str) or not LABEL.fullmatch(scheme)
            or not isinstance(certificate, str) or not re.fullmatch(r"[0-9A-F]{40}", certificate)
            or not isinstance(provisions, dict) or profile["bundleId"] not in provisions
            or any(not LABEL.fullmatch(key) or not isinstance(value, str) or not LABEL.fullmatch(value)
                   for key, value in provisions.items())):
        fail("DELIVERY_CONFIG", "Administrator iOS scheme and manual signing configuration are required.", 2)
    # Provisioning profiles are copied into the isolated HOME under both
    # supported Xcode locations. The user's configured keychain supplies keys.
    for relative in ("Library/Developer/Xcode/UserData/Provisioning Profiles",
                     "Library/MobileDevice/Provisioning Profiles"):
        profiles_dir = work / relative
        profiles_dir.mkdir(parents=True)
        for provision in map(Path, profile["provisioningFiles"]):
            if provision.suffix != ".mobileprovision":
                fail("DELIVERY_CONFIG", "An iOS provisioning file has an unexpected extension.", 2)
            destination = profiles_dir / provision.name
            if destination.exists():
                fail("DELIVERY_CONFIG", "Administrator provisioning filenames must be unique.", 2)
            shutil.copyfile(provision, destination)
    archive = work / "app.xcarchive"
    options = work / "ExportOptions.plist"
    with options.open("wb") as out:
        plistlib.dump({
            "method": "app-store-connect", "destination": "export", "signingStyle": "manual",
            "teamID": team, "signingCertificate": certificate, "provisioningProfiles": provisions,
            "manageAppVersionAndBuildNumber": False,
        }, out)
    tool = profile["xcodebuild"]
    flag = "-workspace" if project.suffix == ".xcworkspace" else "-project"
    signing = ["CODE_SIGN_STYLE=Manual", "ENABLE_USER_SCRIPT_SANDBOXING=YES",
               f"DEVELOPMENT_TEAM={team}", f"CODE_SIGN_IDENTITY={certificate}"]
    if len(provisions) == 1:
        signing.append("PROVISIONING_PROFILE_SPECIFIER=" + provisions[profile["bundleId"]])
    command([tool, flag, str(source / project), "-scheme", scheme, "-configuration", "Release",
             "-sdk", "iphoneos", "-destination", "generic/platform=iOS", "-derivedDataPath", str(work / "derived"),
             "-clonedSourcePackagesDirPath", str(work / "packages"), "-disablePackageRepositoryCache",
             "-onlyUsePackageVersionsFromResolvedFile", "-skipPackageUpdates", "-archivePath", str(archive),
             *signing, "clean", "archive"],
            source, profile["timeout"], "DELIVERY_ARCHIVE", env=env)
    app = _one(archive / "Products" / "Applications", "*.app")
    scan_directory(app)
    _ios_bundle(app, profile, work, env)
    export = work / "export"
    command([tool, "-exportArchive", "-archivePath", str(archive), "-exportOptionsPlist", str(options),
             "-exportPath", str(export)], work, profile["timeout"], "DELIVERY_EXPORT", env=env)
    artifact = _one(export, "*.ipa")
    extracted = work / "ipa"
    scan_zip(artifact, extracted)
    fingerprint = _ios_bundle(_one(extracted / "Payload", "*.app"), profile, work, env)
    return artifact, fingerprint


def build_android(source, work, profile, env):
    project = source / checked_path(profile["gradleProject"]) if "gradleProject" in profile else source
    artifact_kind = profile.get("artifactKind")
    output_path = checked_path(profile.get("gradleOutput"))
    expected = profile.get("certificateSha256")
    if (artifact_kind not in ("aab", "apk") or output_path.suffix != "." + artifact_kind
            or not isinstance(expected, str) or not DIGEST.fullmatch(expected)):
        fail("DELIVERY_CONFIG", "Administrator Android output and certificate fingerprint are required.", 2)
    command([profile["gradle"], "--no-daemon", "--offline", "--gradle-user-home", str(work / "gradle"),
             "--project-cache-dir", str(work / "gradle-cache"), "clean",
             "bundleRelease" if artifact_kind == "aab" else "assembleRelease"],
            project, profile["timeout"], "DELIVERY_GRADLE", env=env)
    artifact = (source / output_path).resolve()
    if not artifact.is_relative_to(source) or not artifact.is_file():
        fail("DELIVERY_ARTIFACT", "The Gradle Release output is missing.")
    names = scan_zip(artifact)
    tools = profile["tools"]

    def inspect(argv):
        return command(argv, work, 120, "DELIVERY_SIGNATURE", env=env, limit=2 * 1024 * 1024).decode("utf-8", "replace")

    if artifact_kind == "apk":
        if "androidmanifest.xml" not in names or "classes.dex" not in names:
            fail("DELIVERY_ARTIFACT", "Expected an APK application payload.")
        certificate_output = inspect([tools["apksigner"], "verify", "--print-certs", str(artifact)])
        fingerprints = re.findall(r"^Signer #\d+ certificate SHA-256 digest: ([0-9a-fA-F]{64})$",
                                  certificate_output, re.M)
        summary = inspect([tools["aapt2"], "dump", "badging", str(artifact)])
        if (not re.search(r"^package: name='" + re.escape(profile["bundleId"]) + r"'", summary, re.M)
                or "application-debuggable" in summary):
            fail("DELIVERY_SIGNATURE", "The Android package is debuggable or has an unexpected package ID.")
    else:
        if "base/manifest/androidmanifest.xml" not in names or "base/dex/classes.dex" not in names:
            fail("DELIVERY_ARTIFACT", "Expected an Android App Bundle application payload.")
        trust_store = tools["androidTrustStore"]
        inspect([tools["jarsigner"], "-verify", "-strict", "-keystore", str(trust_store), str(artifact)])
        # macOS JDKs may take the display language from System Settings
        # even with LC_ALL=C. Keep the certificate labels deterministic.
        certificate_output = inspect([tools["keytool"], "-J-Duser.language=en", "-J-Duser.country=US",
                                      "-printcert", "-jarfile", str(artifact)])
        if len(re.findall(r"^Signer #\d+:", certificate_output, re.M)) != 1:
            fail("DELIVERY_SIGNATURE", "Expected one Android App Bundle signer.")
        fingerprints = re.findall(r"^\s*SHA256:\s*([0-9A-Fa-f:]{95})\s*$", certificate_output, re.M)
        manifest = inspect([tools["java"], "-jar", tools["bundletool"], "dump", "manifest", "--bundle=" + str(artifact)])
        from xml.etree import ElementTree
        try:
            root = ElementTree.fromstring(manifest)
        except ElementTree.ParseError:
            fail("DELIVERY_SIGNATURE", "The Android App Bundle manifest could not be parsed.")
        application = root.find("application")
        if (root.get("package") != profile["bundleId"] or application is None
                or application.get("{http://schemas.android.com/apk/res/android}debuggable", "false") != "false"):
            fail("DELIVERY_SIGNATURE", "The Android package is debuggable or has an unexpected package ID.")
    if re.search(r"(?:^|[, :])CN\s*=\s*Android Debug(?:[,\r\n]|$)", certificate_output, re.I | re.M):
        fail("DELIVERY_SIGNATURE", "The Android release uses a development signing identity.")
    if not fingerprints or fingerprints[0].replace(":", "").lower() != expected or (
            artifact_kind == "apk" and len(fingerprints) != 1):
        fail("DELIVERY_SIGNATURE", "The Android signing certificate does not match the administrator pin.")
    return artifact, expected


def sandbox_build(source, work, profile, env, manifest):
    kind = "ipa" if profile["platform"] == "ios" else profile.get("artifactKind", "aab")
    if kind not in ("ipa", "aab", "apk"):
        fail("DELIVERY_CONFIG", "Invalid sandbox artifact kind.", 2)
    artifact = work / ("release." + kind)
    adapter_command(profile, [profile["signer"], "build", str(source), str(manifest), str(artifact)],
                    work, "DELIVERY_TEST_SIGNER", env=env)
    if not artifact.is_file() or artifact.is_symlink():
        fail("DELIVERY_ARTIFACT", "The sandbox signer did not produce its expected output.")
    scan_zip(artifact)
    result = decode(adapter_command(profile, [profile["signer"], "verify", str(manifest), str(artifact)],
                                    work, "DELIVERY_TEST_SIGNER", env=env, limit=8192),
                    "DELIVERY_TEST_SIGNER")
    fingerprint = result.get("fingerprint")
    if (result.get("valid") is not True or not isinstance(fingerprint, str) or not DIGEST.fullmatch(fingerprint)
            or fingerprint != profile.get("certificateSha256")):
        fail("DELIVERY_SIGNATURE", "The sandbox artifact signature could not be verified.")
    return artifact, fingerprint
