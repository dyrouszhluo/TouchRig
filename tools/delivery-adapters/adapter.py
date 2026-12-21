#!/usr/bin/python3
"""Administrator-installed AppLoop verifier and App Store Connect distributor."""

import hashlib
import json
import os
import plistlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

DIGEST = re.compile(r"[0-9a-f]{64}")
GIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){0,2}")
STAGES = ("upload", "beta", "publish")
SMOKE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
NON_SMOKE_BUILTINS = {"scan-login", "scan-success", "scan-blank"}
SMOKE_FALLBACK = "in-process-with-xcuitest-fallback"
SMOKE_DRIVERS = ("in-process", "xcuitest")
RUN_ID = re.compile(r"[0-9a-f]{32}")
MAX_EVIDENCE_AGE = 7 * 24 * 60 * 60
PROBE_KINDS = ("release", "journey", "physical")
PROBE_FAILURE_CODES = ("APP_CRASHED", "APP_EXITED", "APP_BUILD_FAILED", "BUILD_FAILED",
                       "UI_ASSERTION", "CLEANUP_FAILED", "MISSING_CAPABILITY")

# Set these at installation. AppLoop fingerprints this executable in its profile.
POLICY_SHA256 = "UNCONFIGURED"
WORKER_SHA256 = "UNCONFIGURED"


class Rejected(ValueError):
    pass


class VerificationFailed(Rejected):
    def __init__(self, kind, code=None):
        super().__init__("Candidate verification failed")
        self.detail = {"kind": kind, "code": code if code in PROBE_FAILURE_CODES else "VERIFICATION_FAILED"}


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


def run_json(argv, cwd, work, env, timeout, *, statuses=(0,)):
    with tempfile.TemporaryFile(dir=work) as output:
        result = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        require(result.returncode in statuses)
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


def required_names(names):
    require(isinstance(names, list) and 1 <= len(names) <= 100
            and all(isinstance(name, str) and 1 <= len(name) <= 128 for name in names)
            and len(set(names)) == len(names))
    return set(names)


def check_results(results, required):
    require(isinstance(results, list) and 1 <= len(results) <= 1000)
    passed = set()
    for row in results:
        require(isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"]
                and row.get("passed") is True)
        passed.add(row["name"])
    require(required <= passed)


def candidate_policy(config, review, policy_sha):
    candidate = config.get("candidate")
    if "verificationId" not in review and candidate is None:
        return None
    require(matches(DIGEST, review.get("deliveryId")) and matches(DIGEST, review.get("verificationId"))
            and review.get("candidatePolicySha256") == policy_sha and isinstance(candidate, dict))
    build = review.get("buildConfiguration")
    require(isinstance(build, dict) and build.get("configuration") == "Release")
    require(set(candidate) in ({"maxAgeSeconds", *PROBE_KINDS}, {"maxAgeSeconds", "runner", *PROBE_KINDS}))
    require(type(candidate["maxAgeSeconds"]) is int and 1 <= candidate["maxAgeSeconds"] <= MAX_EVIDENCE_AGE)
    for kind in PROBE_KINDS:
        probe = candidate[kind]
        require(isinstance(probe, dict)
                and set(probe) == {"executable", "executableSha256", "check", "checks", "settings", "timeoutSeconds"}
                and matches(LABEL, probe["check"]) and isinstance(probe["settings"], dict)
                and type(probe["timeoutSeconds"]) is int and 1 <= probe["timeoutSeconds"] <= 3600
                and matches(DIGEST, probe["executableSha256"]))
        names = required_names(probe["checks"])
        if kind == "release":
            require("startup" in names)
            if review["platform"] == "ios":
                require(all(isinstance(build.get(key), str) and build[key] == probe["settings"].get(setting)
                            for key, setting in (("xcodeProject", "project"), ("scheme", "scheme"))))
    return candidate


def source_copy(source, directory):
    directory.mkdir()
    return shutil.copytree(source, directory / "source")


def run_probe(probe, source, work, review, policy_sha, kind):
    executable = trusted_file(probe["executable"])
    require(file_sha(executable) == probe["executableSha256"])
    isolated = work / kind
    snapshot = source_copy(source, isolated)
    request_id = uuid4().hex
    request = isolated / "request.json"
    request.write_bytes(encode({"requestId": request_id, "review": review, "policySha256": policy_sha,
                                "kind": kind, "check": probe["check"], "settings": probe["settings"]}))
    report = run_json([str(executable), "verify", str(snapshot), str(request)], isolated, isolated,
                      {**process_env(isolated), "APPLOOP_HOME": str(isolated / "state")}, probe["timeoutSeconds"])
    require(report.get("requestId") == request_id)
    if report.get("outcome") == "failed":
        failure = report.get("failure")
        raise VerificationFailed(kind, failure.get("code") if isinstance(failure, dict) else None)
    require(report.get("outcome") == "passed" and type(report.get("exitCode")) is int and report["exitCode"] == 0
            and report.get("cleanup") == "complete" and report.get("fresh") is True
            and report.get("replayed") is False and "failure" in report and report["failure"] is None
            and all(matches(DIGEST, report.get(key)) for key in ("appDigest", "environmentDigest")))
    ios = review["platform"] == "ios"
    configurations = {
        "journey": ("Debug-iphonesimulator", "simulator") if ios else ("Debug-android-emulator", "emulator"),
        "physical": ("Release-iphoneos" if ios else "Release-android-device", "physical"),
        "release": ("Release-iphonesimulator", "simulator") if ios else ("Release-android-emulator", "emulator"),
    }
    require((report.get("configuration"), report.get("layer")) == configurations[kind])
    if kind == "release":
        require(report.get("debugBridge") is False)
    check_results(report.get("checks"), required_names(probe["checks"]))
    return report


def run_runner(settings, executable, work, review, reports, pins):
    require(isinstance(settings, dict) and set(settings) == {
        "checkout", "clientHome", "projectId", "profile", "scenario", "timeoutSeconds",
    })
    project_id, profile, scenario = (settings[key] for key in ("projectId", "profile", "scenario"))
    require(all(matches(LABEL, value) for value in (project_id, profile, scenario)) and scenario in pins)
    timeout = settings["timeoutSeconds"]
    require(type(timeout) is int and 1 <= timeout <= 3600)
    checkout = Path(settings["checkout"])
    require(checkout.is_absolute() and checkout.resolve() == checkout and checkout.is_dir())
    home = private_dir(settings["clientHome"])
    isolated = work / "runner"
    isolated.mkdir(mode=0o700)
    env = {**process_env(isolated), "HOME": str(home), "APPLOOP_HOME": str(isolated / "state")}
    command = [str(executable), "--project", str(checkout), "--json", "runner"]
    request_id = uuid4().hex
    identity = {"projectId": project_id, "profile": profile, "scenario": scenario,
                "commit": review["commit"], "requestId": request_id}
    job = run_json([*command, "submit", "--project-id", project_id, "--profile", profile, "--scenario", scenario,
                    "--commit", review["commit"], "--request-id", request_id], isolated, isolated, env, timeout)
    job_id = job.get("jobId")
    require(matches(RUN_ID, job_id) and job.get("replayed") is False
            and all(job.get(key) == value for key, value in identity.items()))
    expected = reports[scenario]
    total = expected["acceptance"]["expectedAssertions"]
    drivers = sha(encode([row["driver"] for row in expected["assertions"]]))
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            report = run_json([*command, "report", "--job-id", job_id], isolated, isolated, env,
                              max(0.01, deadline - time.monotonic()), statuses=(0, 1, 3, 4))
            require(report.get("jobId") == job_id and all(report.get(key) == value for key, value in identity.items()))
            if report.get("state") in ("queued", "preparing", "running"):
                time.sleep(min(1, max(0, deadline - time.monotonic())))
                continue
            evidence = report.get("evidence")
            require(isinstance(evidence, dict))
            if report.get("state") != "passed":
                raise VerificationFailed("runner", evidence.get("failureCode"))
            require(evidence.get("outcome") == "passed" and evidence.get("exitCode") == 0
                    and evidence.get("cleanup") == "complete" and evidence.get("failureCode") is None
                    and evidence.get("truncated") is False and evidence.get("assertionCount") == total
                    and evidence.get("assertions") == [{"index": n, "passed": True} for n in range(1, total + 1)])
            measured = evidence.get("candidate")
            require(isinstance(measured, dict) and measured.get("specDigest") == pins[scenario]
                    and measured.get("sourceDigest") == expected["provenance"]["sourceDigest"]
                    and measured.get("driversDigest") == drivers
                    and all(matches(DIGEST, measured.get(key)) for key in ("appDigest", "environmentDigest")))
            return report
        raise VerificationFailed("runner")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        try:
            run_json([*command, "cancel", "--job-id", job_id], isolated, isolated, env, 10)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        raise


def verify(config, source, manifest, policy_sha=None):
    require(config["kind"] == "verifier")
    review = read_json(manifest)
    for field in ("platform", "bundleId"):
        require(review[field] == config[field])
    require(review["mode"] == "production" and source.is_dir())
    require(matches(GIT_ID, review["commit"]) and matches(GIT_ID, review["tree"]))
    require(matches(DIGEST, review["profileDigest"]))
    policy_sha = policy_sha or sha(encode(config))
    candidate = candidate_policy(config, review, policy_sha)
    executable = trusted_file(config["apploop"])
    evidence_dir = private_dir(config["evidence"])
    timeout = config["scenarioTimeout"]
    require(type(timeout) is int and 1 <= timeout <= 3600)
    suites = config["scenarios"]
    require(isinstance(suites, dict) and bool(suites))
    for name, required in suites.items():
        require(matches(LABEL, name) and name != "offline-check")
        required_names(required)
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
    if candidate is not None:
        require(bool(pins) and len(suites) <= 32)
    reports = {}
    tests = 0
    started = int(time.time())
    with tempfile.TemporaryDirectory(prefix="apploop-verifier-", dir="/tmp") as temp:
        work = Path(temp)
        env = {**process_env(work), "APPLOOP_HOME": str(work / "state")}
        for name, required in suites.items():
            snapshot = source_copy(source, work / ("scenario-" + name)) if candidate is not None else source
            report = run_json([str(executable), "--project", str(snapshot), "scenario", "run", name,
                               "--fresh", "--json"], work, work, env, timeout)
            require(report["scenario"] == name and report["outcome"] == "passed"
                    and type(report["exitCode"]) is int and report["exitCode"] == 0
                    and report["cleanup"] == "complete" and report["failure"] is None)
            check_results(report["assertions"], set(required))
            if candidate is not None:
                require(report.get("fresh") is True and report.get("replayed") is False
                        and matches(RUN_ID, report.get("runId")) and report.get("variant") == "fixed")
            inputs = report.get("inputs")
            report_is_smoke = ("acceptance" in report
                               or (isinstance(inputs, dict) and inputs.get("driver") in SMOKE_DRIVERS))
            if report_is_smoke or name in pins:
                require(name in pins)
                verify_smoke_evidence(report, pins[name])
            tests += len(required)
            reports[name] = report
        extra, proofs = {}, {"scenario": {"reportSha256": sha(encode(reports)), "checks": tests}}
        if candidate is not None:
            for kind in (*PROBE_KINDS, "runner"):
                if kind not in candidate:
                    continue
                try:
                    if kind == "runner":
                        report = run_runner(candidate[kind], executable, work, review, reports, pins)
                        checks = report["evidence"]["assertionCount"]
                    else:
                        report = run_probe(candidate[kind], source, work, review, policy_sha, kind)
                        checks = len(candidate[kind]["checks"])
                except VerificationFailed as error:
                    return {"outcome": "failed", "exitCode": 1, "failure": error.detail}
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                    return {"outcome": "failed", "exitCode": 1, "failure": VerificationFailed(kind).detail}
                proofs[kind] = {"reportSha256": sha(encode(report)), "checks": checks}
                extra[kind] = report
                tests += checks
    evidence = {"review": review, "policySha256": policy_sha, "reports": reports}
    response = {"outcome": "passed", "exitCode": 0, "commit": review["commit"], "tree": review["tree"], "tests": tests}
    if candidate is not None:
        verified, expires = int(time.time()), started + candidate["maxAgeSeconds"]
        require(verified < expires)
        summary = {"version": 1, "policySha256": policy_sha, "verifiedAt": verified, "expiresAt": expires,
                   "proofs": proofs, **{key: review[key] for key in ("deliveryId", "verificationId", "commit", "tree",
                                                                    "profileDigest", "buildConfiguration")}}
        evidence.update(candidate=summary, probes=extra)
        response["candidate"] = summary
    evidence_bytes = encode(evidence)
    digest = sha(evidence_bytes)
    with tempfile.NamedTemporaryFile(dir=evidence_dir, prefix="report-") as stream:
        stream.write(evidence_bytes)
        stream.flush()
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, evidence_dir / (digest + ".json"))
        except FileExistsError:
            require(file_sha(evidence_dir / (digest + ".json")) == digest)
        directory_fd = os.open(evidence_dir, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    return {**response, "reportSha256": digest}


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


def ios_publish_target(db, config, request, policy):
    previous, build_id = predecessor(db, request, policy)
    receipt = object_json(record(db, request["previousKey"])[2])
    require(receipt["stage"] == "beta" and receipt["appId"] == config["appId"]
            and receipt["groupId"] == config["betaGroupId"] and receipt["key"] == request["previousKey"]
            and receipt["sha256"] == request["sha256"] and receipt["version"] == previous["version"]
            and receipt["build"] == previous["build"] and matches(LABEL, build_id))
    return {"bundleId": config["bundleId"], "destination": config["destination"],
            "artifactSha256": request["sha256"], "certificateSha256": request["certificateSha256"],
            "betaReceiptSha256": request["prerequisite"], "version": previous["version"],
            "build": previous["build"], "buildId": build_id, "groupId": receipt["groupId"]}


def publish_target(config, manifest):
    request = checked_request(config, manifest)
    require(request["stage"] == "publish")
    with closing(ledger(config)) as db:
        return {"target": ios_publish_target(db, config, request, sha(encode(config)))}


def check_publish_evidence(evidence, target):
    require(isinstance(evidence, dict) and evidence.keys() == {"sha256", "expiresAt", "target", "storeVersionId"}
            and matches(DIGEST, evidence["sha256"]) and matches(LABEL, evidence["storeVersionId"])
            and type(evidence["expiresAt"]) is int and time.time() < evidence["expiresAt"]
            and evidence["target"] == target)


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
            if stage != "upload":
                predecessor(db, request, policy)
            return {"state": "absent", "key": key}
        version = build = None
        if artifact is not None:
            version, build = ipa_version(artifact, request["sha256"], request["bundleId"])
        if current is None:
            context = {"request": request, "policy": policy, "version": version, "build": build}
            if stage != "upload":
                previous, context["buildId"] = predecessor(db, request, policy)
                require(previous["version"] == version and previous["build"] == build)
            if stage == "publish":
                target = ios_publish_target(db, config, request, policy)
                evidence = request.get("publishEvidence")
                check_publish_evidence(evidence, target)
            preflight = store_worker(config, root, "preflight", context)
            require(preflight.get("ready") is True)
            if stage == "publish":
                check_publish_evidence(evidence, target)
                require(preflight["storeVersionId"] == evidence["storeVersionId"])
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
        return verify(config, *args, policy_sha=POLICY_SHA256)
    if argv[:1] == ["publish-target"] and len(args) == 1:
        return publish_target(config, *args)
    if ((argv[:1] in (["lookup"], ["observe"]) and len(args) == 1)
            or (argv[:1] in (["submit"], ["retry"]) and len(args) == 2)):
        return distribute(config, root, *args)
    raise Rejected("Unsupported adapter operation")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(encode(main(sys.argv[1:])).decode())
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, zipfile.BadZipFile,
            subprocess.SubprocessError):
        sys.exit("AppLoop release adapter rejected the operation.")
