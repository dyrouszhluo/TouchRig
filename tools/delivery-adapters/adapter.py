#!/usr/bin/python3
"""Administrator-installed AppLoop verifier and App Store Connect distributor."""

import hashlib
import json
import os
import plistlib
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

DIGEST = re.compile(r"[0-9a-f]{64}")
GIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){0,2}")
STAGES = ("upload", "beta", "publish")
SMOKE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
NON_SMOKE_BUILTINS = {"scan-login", "scan-success", "scan-blank"}
SMOKE_FALLBACK = "in-process-with-xcuitest-fallback"
SMOKE_DRIVERS = ("in-process", "xcuitest")

# Set these at installation. AppLoop fingerprints this executable in its profile.
POLICY_SHA256 = "UNCONFIGURED"
WORKER_SHA256 = "UNCONFIGURED"


class Rejected(ValueError):
    pass


def require(condition):
    if not condition:
        raise Rejected("Invalid adapter input or administrator policy")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def file_sha(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def object_json(data):
    item = json.loads(data)
    require(isinstance(item, dict))
    return item


def read_json(path, limit=65536):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit)
    return object_json(raw)


def trusted_file(value):
    path = Path(value)
    require(path.is_absolute() and path == path.resolve() and path.is_file())
    for entry in (path, *path.parents):
        settings = entry.lstat()
        require(settings.st_uid == 0 and not settings.st_mode & 0o022
                and not stat.S_ISLNK(settings.st_mode))
    return path


def private_dir(value):
    path = Path(value)
    require(path.is_absolute() and path == path.resolve())
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    return path


def process_env(work):
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(work), "TMPDIR": str(work),
            "LANG": "en_US.UTF-8", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0"}


def run_json(argv, cwd, work, env, timeout):
    with tempfile.TemporaryFile(dir=work) as output:
        subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                       stderr=subprocess.DEVNULL, timeout=timeout, check=True)
        output.seek(0)
        raw = output.read(2 * 1024 * 1024 + 1)
    require(len(raw) <= 2 * 1024 * 1024)
    return object_json(raw)


def verify_smoke_evidence(report, pin):
    # The adapter is installed separately from AppLoop. Recompute the v1
    # commitments here using policy and evidence from their respective sources.
    require(report.get("fresh") is True and report.get("replayed") is False)
    provenance = report.get("provenance")
    require(isinstance(provenance, dict) and type(provenance.get("version")) is int
            and provenance["version"] == 1 and provenance.get("status") == "measured"
            and provenance.get("configuration") == "Debug-iphonesimulator"
            and provenance.get("dataBaseline") == "disposable-empty"
            and all(matches(DIGEST, provenance.get(key)) for key in ("sourceDigest", "appDigest", "envFingerprint")))
    spec = report.get("acceptance")
    require(isinstance(spec, dict) and type(spec.get("version")) is int and spec["version"] == 1)
    count = spec.get("expectedAssertions")
    semantics = spec.get("semanticsDigest")
    policy = spec.get("driverPolicy")
    require(type(count) is int and 1 <= count <= 101 and matches(DIGEST, semantics)
            and policy in (*SMOKE_DRIVERS, SMOKE_FALLBACK))
    require(spec.get("specDigest") == pin
            and sha(encode(["apploop-smoke-spec", 1, semantics, count, policy])) == pin)
    assertions = report["assertions"]
    require(len(assertions) == count and assertions[0]["name"] == "foreground UI")
    previous_driver = None
    for step, assertion in enumerate(assertions):
        driver = assertion.get("driver")
        require(type(assertion.get("step")) is int and assertion["step"] == step
                and assertion.get("assertionId") == sha(encode(["apploop-smoke-assertion", 1, pin, step]))
                and driver in SMOKE_DRIVERS and (policy == SMOKE_FALLBACK or policy == driver)
                and (previous_driver != "xcuitest" or driver == previous_driver))
        previous_driver = driver


def verify(config, source, manifest):
    require(config["kind"] == "verifier")
    review = read_json(manifest)
    for field in ("platform", "bundleId"):
        require(review[field] == config[field])
    require(review["mode"] == "production" and source.is_dir())
    require(matches(GIT_ID, review["commit"]) and matches(GIT_ID, review["tree"]))
    require(matches(DIGEST, review["profileDigest"]))
    executable = trusted_file(config["apploop"])
    evidence = private_dir(config["evidence"])
    timeout = config["scenarioTimeout"]
    require(type(timeout) is int and 1 <= timeout <= 3600)
    suites = config["scenarios"]
    require(isinstance(suites, dict) and bool(suites))
    for name, required in suites.items():
        require(matches(LABEL, name) and name != "offline-check")
        require(isinstance(required, list) and bool(required)
                and all(isinstance(item, str) and item for item in required)
                and len(set(required)) == len(required))
    pins = config.get("specDigests", {})
    require(isinstance(pins, dict) and pins.keys() <= suites.keys()
            and all(matches(DIGEST, digest) for digest in pins.values()))
    smoke_names = {
        name for name in suites
        if name == "ios-smoke" or (
            name not in NON_SMOKE_BUILTINS and matches(SMOKE_NAME, name)
            and (source / ".apploop" / "smoke" / (name + ".json")).is_file()
        )
    }
    require(smoke_names <= pins.keys())
    reports = {}
    tests = 0
    with tempfile.TemporaryDirectory(prefix="apploop-verifier-", dir="/tmp") as temp:
        work = Path(temp)
        env = {**process_env(work), "APPLOOP_HOME": str(work / "state")}
        for name, required in suites.items():
            report = run_json([str(executable), "--project", str(source), "scenario", "run", name,
                               "--fresh", "--json"], work, work, env, timeout)
            require(report["scenario"] == name and report["outcome"] == "passed"
                    and type(report["exitCode"]) is int and report["exitCode"] == 0
                    and report["cleanup"] == "complete" and report["failure"] is None)
            assertions = report["assertions"]
            require(isinstance(assertions, list) and bool(assertions))
            passed = set()
            for assertion in assertions:
                require(isinstance(assertion, dict)
                        and isinstance(assertion["name"], str) and assertion["name"]
                        and assertion["passed"] is True)
                passed.add(assertion["name"])
            require(set(required) <= passed)
            inputs = report.get("inputs")
            report_is_smoke = ("acceptance" in report
                               or (isinstance(inputs, dict) and inputs.get("driver") in SMOKE_DRIVERS))
            if report_is_smoke or name in pins:
                require(name in pins)
                verify_smoke_evidence(report, pins[name])
            tests += len(required)
            reports[name] = report
    evidence_bytes = encode({"review": review, "policySha256": sha(encode(config)), "reports": reports})
    digest = sha(evidence_bytes)
    with tempfile.NamedTemporaryFile(dir=evidence, prefix="report-") as stream:
        stream.write(evidence_bytes)
        stream.flush()
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, evidence / (digest + ".json"))
        except FileExistsError:
            require(file_sha(evidence / (digest + ".json")) == digest)
        directory_fd = os.open(evidence, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    return {"outcome": "passed", "exitCode": 0, "commit": review["commit"],
            "tree": review["tree"], "tests": tests, "reportSha256": digest}


def ledger(config, initialize=False):
    path = private_dir(config["ledger"]) / "operations.sqlite3"
    if initialize:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
    try:
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA fullfsync = ON")
        if initialize:
            with db:
                db.execute("""CREATE TABLE operations (
                          key TEXT PRIMARY KEY, stage TEXT NOT NULL,
                          target TEXT NOT NULL, context TEXT NOT NULL,
                          acknowledged INTEGER NOT NULL DEFAULT 0, receipt TEXT,
                          UNIQUE (stage, target))""")
        return db
    except BaseException:
        db.close()
        raise


def ipa_version(artifact, digest, bundle_id):
    require(artifact.suffix == ".ipa" and artifact.is_file() and file_sha(artifact) == digest)
    with zipfile.ZipFile(artifact) as archive:
        candidates = [entry for entry in archive.infolist()
                      if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", entry.filename)]
        require(len(candidates) == 1 and candidates[0].file_size <= 1024 * 1024)
        info = plistlib.loads(archive.read(candidates[0]))
    require(info["CFBundleIdentifier"] == bundle_id)
    version, build = info["CFBundleShortVersionString"], info["CFBundleVersion"]
    require(matches(VERSION, version) and matches(VERSION, build))
    # Avoid equivalent Apple version identifiers occupying different ledger keys.
    require(all(str(int(part)) == part for value in (version, build) for part in value.split(".")))
    return version, build


def version_slot(value):
    parts = value.split(".")
    return ".".join(parts + ["0"] * (3 - len(parts)))


def operation_key(config, digest, stage):
    return sha(encode(["production", "ios", config["destination"], config["bundleId"], digest, stage]))


def checked_request(config, manifest):
    require(config["kind"] == "app-store-connect")
    request = read_json(manifest)
    for field in ("bundleId", "destination", "certificateSha256"):
        require(request[field] == config[field])
    require(request["mode"] == "production" and request["platform"] == "ios")
    stage, digest = request["stage"], request["sha256"]
    require(stage in STAGES and matches(DIGEST, digest))
    require(request["key"] == operation_key(config, digest, stage))
    if stage == "upload":
        require("previousKey" not in request and request["prerequisite"] == digest)
    else:
        require(request["previousKey"] == operation_key(config, digest, STAGES[STAGES.index(stage) - 1])
                and matches(DIGEST, request["prerequisite"]))
    return request


def store_worker(config, root, command, context, artifact=None):
    ruby = trusted_file(config["ruby"])
    worker = trusted_file(str(root / "app_store.rb"))
    require(file_sha(worker) == WORKER_SHA256)
    require(matches(VERSION, config["fastlaneVersion"]))
    require(type(config["storeTimeout"]) is int and 1 <= config["storeTimeout"] <= 3600)
    gem_root = Path(config["gemHome"])
    # All code in this dedicated gem tree is provisioned by the administrator.
    trusted_file(str(gem_root / "specifications" / ("fastlane-" + config["fastlaneVersion"] + ".gemspec")))
    key_file = trusted_file(config["apiKey"])
    require(not key_file.stat().st_mode & 0o007)
    with tempfile.TemporaryDirectory(prefix="apploop-store-", dir="/tmp") as temp:
        work = Path(temp)
        input_file = work / "request.json"
        input_file.write_bytes(encode(context))
        args = [str(ruby), str(worker), command, str(input_file)]
        if artifact is not None:
            args.append(str(artifact))
        env = {**process_env(work), "GEM_HOME": str(gem_root), "GEM_PATH": str(gem_root),
               "FASTLANE_SKIP_UPDATE_CHECK": "1", "FASTLANE_OPT_OUT_USAGE": "1", "CI": "true"}
        return run_json(args, work, work, env, config["storeTimeout"])


def record(db, key):
    row = db.execute("SELECT context, acknowledged, receipt FROM operations WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    return object_json(row[0]), row[1], row[2]


def predecessor(db, request, policy):
    old = record(db, request["previousKey"])
    require(old is not None and old[0]["policy"] == policy and old[2]
            and sha(old[2].encode()) == request["prerequisite"])
    context = old[0]
    require(context["request"]["sha256"] == request["sha256"])
    return context, object_json(old[2])["buildId"]


def distribute(config, root, manifest, artifact=None):
    request = checked_request(config, manifest)
    key, stage = request["key"], request["stage"]
    policy = sha(encode(config))
    pending = {"state": "pending", "key": key}
    with closing(ledger(config)) as db:
        current = record(db, key)
        if current is None and artifact is None:
            # The single original ledger records every store write before dispatch.
            # Before any write, submit will also check the exact remote target.
            return {"state": "absent", "key": key}
        version = build = None
        if artifact is not None:
            version, build = ipa_version(artifact, request["sha256"], request["bundleId"])
        if current is None:
            context = {"request": request, "policy": policy, "version": version, "build": build}
            if stage != "upload":
                previous, context["buildId"] = predecessor(db, request, policy)
                require(previous["version"] == version and previous["build"] == build)
            preflight = store_worker(config, root, "preflight", context)
            require(preflight.get("ready") is True)
            if stage == "publish":
                require(matches(LABEL, preflight["storeVersionId"]))
                context["storeVersionId"] = preflight["storeVersionId"]
            target = version_slot(version)
            if stage != "publish":
                target += ":" + version_slot(build)
            with db:
                inserted = db.execute("INSERT OR IGNORE INTO operations(key, stage, target, context) "
                                      "VALUES (?, ?, ?, ?)", (key, stage, target, encode(context).decode()))
            if inserted.rowcount == 1:
                try:
                    submitted = store_worker(config, root, "submit", context, artifact if stage == "upload" else None)
                    if submitted.get("acknowledged") is True:
                        with db:
                            db.execute("UPDATE operations SET acknowledged = 1 WHERE key = ?", (key,))
                except (OSError, ValueError, subprocess.SubprocessError):
                    return pending
            current = record(db, key)
            require(current is not None)
        context, acknowledged, receipt = current
        require(context["policy"] == policy)
        stored_request = context["request"]
        require(all(stored_request[field] == request[field] for field in
                    ("stage", "sha256", "bundleId", "destination", "certificateSha256", "prerequisite")))
        if version is not None:
            require(context["version"] == version and context["build"] == build)
        if receipt:
            return {"state": "succeeded", "key": key, "receipt": receipt}
        if stage == "upload" and not acknowledged:
            # A matching build number cannot establish that Apple's upload came from these bytes.
            return pending
        try:
            remote = store_worker(config, root, "confirm", context)
        except (OSError, ValueError, subprocess.SubprocessError):
            return pending
        build_id = remote.get("buildId")
        if not matches(LABEL, build_id) or (stage != "upload" and build_id != context["buildId"]):
            return pending
        if stage == "beta" and remote.get("groupId") != config["betaGroupId"]:
            return pending
        if stage == "publish" and (remote.get("storeVersionId") != context["storeVersionId"]
                                   or remote.get("released") is not True):
            return pending
        fields = {"appId": config["appId"], "key": key, "stage": stage, "sha256": request["sha256"],
                  "buildId": build_id, "version": context["version"], "build": context["build"]}
        if stage == "beta":
            fields["groupId"] = config["betaGroupId"]
        if stage == "publish":
            fields["storeVersionId"] = context["storeVersionId"]
        receipt = encode(fields).decode()
        with db:
            db.execute("UPDATE operations SET receipt = ? WHERE key = ? AND receipt IS NULL", (receipt, key))
        return {"state": "succeeded", "key": key, "receipt": record(db, key)[2]}


def main(argv):
    root = trusted_file(os.path.abspath(__file__)).parent
    policy_file = trusted_file(str(root / "adapter.json"))
    require(file_sha(policy_file) == POLICY_SHA256)
    config = read_json(policy_file)
    args = [Path(value).resolve(strict=True) for value in argv[1:]]
    if argv[:1] == ["init-ledger"] and not args:
        require(config["kind"] == "app-store-connect")
        with closing(ledger(config, initialize=True)):
            pass
        return {"initialized": True}
    if argv[:1] == ["verify"] and len(args) == 2:
        return verify(config, *args)
    if (argv[:1] == ["lookup"] and len(args) == 1) or (argv[:1] == ["submit"] and len(args) == 2):
        return distribute(config, root, *args)
    raise Rejected("Unsupported adapter operation")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(encode(main(sys.argv[1:])).decode())
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, zipfile.BadZipFile,
            subprocess.SubprocessError):
        sys.exit("AppLoop release adapter rejected the operation.")
