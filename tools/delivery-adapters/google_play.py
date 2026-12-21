#!/usr/bin/python3 -I
"""Administrator-installed Google Play distributor for AppLoop."""

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

POLICY_SHA256 = "UNCONFIGURED"
DIGEST = re.compile(r"[0-9a-f]{64}")
PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
STAGES = ("upload", "beta", "publish")
API = "https://androidpublisher.googleapis.com"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/androidpublisher"


class Rejected(ValueError):
    pass


class PlayError(Exception):
    def __init__(self, status):
        self.status = status


class ObservationNeedsEdit(Exception):
    pass


def require(condition):
    if not condition:
        raise Rejected("Invalid Google Play delivery input")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def read_object(path):
    with path.open("rb") as stream:
        raw = stream.read(65537)
    require(len(raw) <= 65536)
    value = json.loads(raw)
    require(isinstance(value, dict))
    return raw, value


def trusted_file(value):
    path = Path(value)
    require(path.is_absolute() and path == path.resolve() and path.is_file())
    for entry in (path, *path.parents):
        info = entry.lstat()
        require(info.st_uid == 0 and not info.st_mode & 0o022)
    return path


def validate_policy(config):
    require(config["kind"] == "google-play")
    require(matches(PACKAGE, config["bundleId"]) and matches(LABEL, config["destination"]))
    require(matches(DIGEST, config["certificateSha256"]))
    require(config["internalTrack"] in ("internal", "qa"))
    require(type(config["apiTimeout"]) is int and 120 <= config["apiTimeout"] <= 1800)


def operation_key(config, digest, stage):
    return sha(encode(["production", "android", config["destination"], config["bundleId"], digest, stage]))


def checked_request(config, manifest):
    _, request = read_object(manifest)
    require(request["mode"] == "production" and request["platform"] == "android")
    for field in ("bundleId", "destination", "certificateSha256"):
        require(request[field] == config[field])
    stage, digest = request["stage"], request["sha256"]
    require(stage in STAGES and matches(DIGEST, digest))
    require(request["key"] == operation_key(config, digest, stage))
    fields = ("key", "stage", "sha256", "bundleId", "destination", "certificateSha256", "prerequisite")
    if stage == "upload":
        require("previousKey" not in request and request["prerequisite"] == digest)
    else:
        previous = STAGES[STAGES.index(stage) - 1]
        require(request["previousKey"] == operation_key(config, digest, previous))
        require(matches(DIGEST, request["prerequisite"]))
        fields += ("previousKey",)
    return {field: request[field] for field in fields}, request.get("publishEvidence")


@contextmanager
def ledger(config, initialize=False):
    root = Path(config["ledger"])
    require(root.is_absolute() and root == root.resolve())
    info = root.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    path = root / "google-play.sqlite3"
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if initialize:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(root / "google-play.lock", flags, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if initialize:
            os.close(os.open(path, flags, 0o600))
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous = FULL")
            db.execute("PRAGMA fullfsync = ON")
            if initialize:
                db.executescript("""
                    CREATE TABLE app (identity BLOB NOT NULL);
                    CREATE TABLE operations (
                        key TEXT PRIMARY KEY, stage TEXT NOT NULL, digest TEXT NOT NULL,
                        binding BLOB NOT NULL, step TEXT NOT NULL, edit TEXT, version INTEGER, receipt TEXT
                    );
                """)
                with db:
                    db.execute("INSERT INTO app VALUES (?)", (ledger_identity(config),))
            else:
                require(db.execute("SELECT identity FROM app").fetchone()[0] == ledger_identity(config))
            yield db
    finally:
        os.close(fd)


def ledger_identity(config):
    return encode({field: config[field] for field in ("bundleId", "destination", "serviceAccount", "internalTrack")})


class Play:
    def __init__(self, config):
        from google.auth.transport.requests import AuthorizedSession, Request
        from google.oauth2 import service_account
        from requests import Session

        path = trusted_file(config["credentials"])
        require(not path.stat().st_mode & 0o007)
        _, info = read_object(path)
        require(info["client_email"] == config["serviceAccount"] and info["token_uri"] == TOKEN_URI)
        credentials = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
        self.token_session = Session()
        self.token_session.trust_env = False
        self.session = AuthorizedSession(credentials, max_refresh_attempts=0,
                                         auth_request=Request(session=self.token_session), refresh_timeout=30)
        self.session.trust_env = False
        self.edits = "/androidpublisher/v3/applications/" + config["bundleId"] + "/edits"
        self.timeout = config["apiTimeout"]

    def close(self):
        self.session.close()
        self.token_session.close()

    def call(self, method, path, *, timeout=30, **kwargs):
        try:
            with self.session.request(method, API + path, timeout=timeout, allow_redirects=False,
                                      stream=True, **kwargs) as response:
                if not 200 <= response.status_code < 300:
                    raise PlayError(response.status_code)
                if method == "DELETE":
                    return None
                raw = bytearray()
                for chunk in response.iter_content(65536):
                    raw.extend(chunk)
                    require(len(raw) <= 2 * 1024 * 1024)
                value = json.loads(raw)
                require(isinstance(value, dict))
                return value
        except PlayError:
            raise
        except Exception:
            # Transport and decoding exceptions may expose URLs, credentials, or raw responses.
            raise PlayError(None) from None

    def insert(self):
        edit = self.call("POST", self.edits, json={})["id"]
        require(matches(LABEL, edit))
        return edit

    def edit_exists(self, edit):
        try:
            require(self.call("GET", f"{self.edits}/{edit}")["id"] == edit)
            return True
        except PlayError as error:
            if error.status in (404, 410):
                return False
            raise

    def delete(self, edit):
        self.call("DELETE", f"{self.edits}/{edit}")

    def upload(self, edit, stream):
        return self.call("POST", f"/upload{self.edits}/{edit}/bundles",
                         params={"uploadType": "media"}, data=stream,
                         headers={"Content-Type": "application/octet-stream"}, timeout=self.timeout)

    def bundles(self, edit):
        return self.call("GET", f"{self.edits}/{edit}/bundles").get("bundles", [])

    def track(self, edit, track):
        return self.call("GET", f"{self.edits}/{edit}/tracks/{track}")

    def update(self, edit, track, release):
        return self.call("PUT", f"{self.edits}/{edit}/tracks/{track}", json={"track": track, "releases": [release]})

    def commit(self, edit, *, send_for_review):
        result = self.call("POST", f"{self.edits}/{edit}:commit",
                           params={"changesNotSentForReview": "false" if send_for_review else "true",
                                   "changesInReviewBehavior": "ERROR_IF_IN_REVIEW"})
        require(result["id"] == edit)


@contextmanager
def artifact_stream(path, expected):
    require(path.suffix == ".aab")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        require(digest.hexdigest() == expected)
        stream.seek(0)
        yield stream


def version_code(bundle):
    value = bundle["versionCode"]
    require(type(value) is int and 1 <= value <= 2100000000)
    return value


def matching_bundle(api, edit, digest):
    candidates = [bundle for bundle in api.bundles(edit) if bundle.get("sha256") == digest]
    require(len(candidates) <= 1)
    return version_code(candidates[0]) if candidates else None


def release_for(key, version):
    return {"status": "completed", "name": "AppLoop " + key[:32], "versionCodes": [str(version)]}


def releases(track, name):
    require(track["track"] == name)
    value = track.get("releases", [])
    require(isinstance(value, list))
    return value


def exact_release(track, name, expected):
    rows = releases(track, name)
    return len(rows) == 1 and all(rows[0].get(field) == value for field, value in expected.items())


def writable_track(track, name, version):
    rows = releases(track, name)
    if not rows:
        return
    require(len(rows) == 1 and rows[0]["status"] == "completed")
    codes = rows[0]["versionCodes"]
    require(len(codes) == 1 and isinstance(codes[0], str) and re.fullmatch(r"[1-9][0-9]{0,9}", codes[0]))
    require(int(codes[0]) < version)


def record(db, key):
    return db.execute("SELECT * FROM operations WHERE key = ?", (key,)).fetchone()


def save_step(db, key, step, edit, version=None):
    with db:
        db.execute("UPDATE operations SET step = ?, edit = ?, version = ? WHERE key = ?",
                   (step, edit, version, key))


def submit(api, db, config, request, stream, previous):
    key, digest, stage = request["key"], request["sha256"], request["stage"]
    edit = previous["edit"] if stage == "beta" else api.insert()
    if stage == "upload":
        require(matching_bundle(api, edit, digest) is None)
        save_step(db, key, "uploading", edit)
        response = api.upload(edit, stream)
        if response.get("sha256") != digest:
            save_step(db, key, "blocked", edit)
            return
        save_step(db, key, "uploading", edit, version_code(response))
        return

    version = previous["version"]
    require(matching_bundle(api, edit, digest) == version)
    internal = config["internalTrack"]
    track = internal if stage == "beta" else "production"
    if stage == "publish":
        require(exact_release(api.track(edit, internal), internal, release_for(previous["key"], version)))
    writable_track(api.track(edit, track), track, version)
    expected = release_for(key, version)
    require(exact_release(api.update(edit, track, expected), track, expected))
    save_step(db, key, "committing", edit, version)
    api.commit(edit, send_for_review=(stage == "publish"))
    save_step(db, key, "committed", edit, version)


def confirm(api, config, request, row, allow_edit):
    digest, stage = request["sha256"], request["stage"]
    edit, version, step = row["edit"], row["version"], row["step"]
    if stage == "upload" and step == "uploading":
        observed = matching_bundle(api, edit, digest)
        return observed if version in (None, observed) else None
    if step not in ("committing", "committed"):
        return None
    if api.edit_exists(edit):
        return None
    if not allow_edit:
        raise ObservationNeedsEdit
    track = config["internalTrack"] if stage == "beta" else "production"
    check = api.insert()
    try:
        if (matching_bundle(api, check, digest) == version
                and exact_release(api.track(check, track), track, release_for(request["key"], version))):
            return version
    finally:
        try:
            api.delete(check)
        except PlayError:
            # The temporary observation edit has no release changes to commit.
            pass
    return None


def android_publish_target(config, policy, request, previous):
    require(previous is not None and previous["stage"] == "beta" and previous["digest"] == request["sha256"]
            and previous["receipt"] and sha(previous["receipt"].encode()) == request["prerequisite"])
    previous_policy, _ = json.loads(previous["binding"])
    receipt = json.loads(previous["receipt"])
    require(previous_policy == policy and receipt["versionCode"] == previous["version"]
            and receipt["track"] == config["internalTrack"] and receipt["bundleId"] == config["bundleId"]
            and receipt["destination"] == config["destination"] and receipt["key"] == request["previousKey"]
            and receipt["sha256"] == request["sha256"])
    installed_certificate = config.get("installedCertificateSha256")
    require(matches(DIGEST, installed_certificate))
    return {"bundleId": config["bundleId"], "destination": config["destination"],
            "artifactSha256": request["sha256"], "certificateSha256": request["certificateSha256"],
            "betaReceiptSha256": request["prerequisite"], "versionCode": version_code(receipt),
            "track": config["internalTrack"], "installedCertificateSha256": installed_certificate}


def publish_target(config, policy, manifest):
    request, _ = checked_request(config, manifest)
    require(request["stage"] == "publish")
    with ledger(config) as db:
        return {"target": android_publish_target(config, policy, request, record(db, request["previousKey"]))}


def check_publish_evidence(evidence, target):
    require(isinstance(evidence, dict) and evidence.keys() == {"sha256", "expiresAt", "target"}
            and matches(DIGEST, evidence["sha256"])
            and type(evidence["expiresAt"]) is int and time.time() < evidence["expiresAt"]
            and evidence["target"] == target)


def distribute(config, policy, manifest, artifact=None, api_factory=Play, *, reconcile=False):
    validate_policy(config)
    request, evidence = checked_request(config, manifest)
    key, stage, digest = request["key"], request["stage"], request["sha256"]
    binding = encode([policy, request])
    pending = {"state": "pending", "key": key}
    input_stream = artifact_stream(artifact, digest) if artifact is not None else nullcontext()
    with input_stream as stream, ledger(config) as db:
        row = record(db, key)
        if row is not None:
            require(row["binding"] == binding)
            if row["receipt"]:
                return {"state": "succeeded", "key": key, "receipt": row["receipt"]}
        previous = None
        if stage != "upload":
            previous = record(db, request["previousKey"])
            require(previous is not None and previous["digest"] == digest and previous["receipt"])
            previous_policy, _ = json.loads(previous["binding"])
            require(previous_policy == policy and sha(previous["receipt"].encode()) == request["prerequisite"])
        if row is None:
            # A second chain could invalidate a staged upload or replace the beta required by publish.
            other = db.execute("""
                SELECT 1 FROM operations AS u WHERE u.stage = 'upload' AND u.digest != ?
                AND NOT EXISTS (SELECT 1 FROM operations AS p WHERE p.stage = 'publish'
                                AND p.digest = u.digest AND p.receipt IS NOT NULL)
            """, (digest,)).fetchone()
            if other:
                return pending
            if stream is None:
                # The original ledger reserves every delivery before a store write.
                return {"state": "absent", "key": key}
            if stage == "publish":
                target = android_publish_target(config, policy, request, previous)
                check_publish_evidence(evidence, target)
        # Existing operations only observe. A reservation is never offered for resubmission.
        try:
            with closing(api_factory(config)) as api:
                dispatch = row is None
                if row is None:
                    if stage == "publish":
                        check_publish_evidence(evidence, target)
                    with db:
                        db.execute("INSERT INTO operations (key, stage, digest, binding, step) VALUES (?, ?, ?, ?, ?)",
                                   (key, stage, digest, binding, "reserved"))
                    submit(api, db, config, request, stream, previous)
                    row = record(db, key)
                version = confirm(api, config, request, row, allow_edit=dispatch or reconcile)
        except ObservationNeedsEdit:
            return {**pending, "reason": "provider-write-required"}
        except (PlayError, Rejected, KeyError, TypeError, AttributeError):
            return pending
        if version is None:
            return pending
        fields = {"key": key, "stage": stage, "bundleId": config["bundleId"],
                  "destination": config["destination"], "sha256": digest, "versionCode": version}
        if stage != "upload":
            fields["track"] = config["internalTrack"] if stage == "beta" else "production"
            fields["previousKey"] = request["previousKey"]
        receipt = encode(fields).decode()
        with db:
            db.execute("UPDATE operations SET receipt = ?, version = ? WHERE key = ?", (receipt, version, key))
        return {"state": "succeeded", "key": key, "receipt": receipt}


def main(argv):
    root = trusted_file(os.path.abspath(__file__)).parent
    raw, config = read_object(trusted_file(root / "adapter.json"))
    require(sha(raw) == POLICY_SHA256)
    validate_policy(config)
    if argv == ["init-ledger"]:
        with ledger(config, initialize=True):
            return {"initialized": True}
    if argv[:1] == ["publish-target"] and len(argv) == 2:
        return publish_target(config, POLICY_SHA256, Path(argv[1]))
    if argv[:1] in (["lookup"], ["observe"]) and len(argv) == 2:
        return distribute(config, POLICY_SHA256, Path(argv[1]))
    if argv[:1] == ["reconcile"] and len(argv) == 2:
        return distribute(config, POLICY_SHA256, Path(argv[1]), reconcile=True)
    if argv[:1] in (["submit"], ["retry"]) and len(argv) == 3:
        return distribute(config, POLICY_SHA256, Path(argv[1]), Path(argv[2]))
    raise Rejected("Unsupported Google Play operation")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(encode(main(sys.argv[1:])).decode())
    except Exception:
        sys.exit("AppLoop Google Play adapter rejected the operation.")
