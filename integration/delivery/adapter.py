#!/usr/bin/python3
"""Offline release verifier, synthetic signer, and local distribution adapter."""

import hashlib
import hmac
import json
import os
import re
import sys
import zipfile
from pathlib import Path

KEY = b"AppLoop fixture signing key, sandbox only"
ROOT = Path(__file__).resolve().parent
LEDGER = ROOT / "ledger"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def emit(record):
    print(json.dumps(record, sort_keys=True))


def build(source, manifest, artifact):
    payload = (source / "app.txt").read_bytes()
    signature = hmac.digest(KEY, manifest.read_bytes() + payload, "sha256")
    with zipfile.ZipFile(artifact, "w") as archive:
        for name, data in ((f"Payload/Fixture.app/{artifact.suffix[1:]}", payload),
                           ("TestSignature", signature)):
            archive.writestr(zipfile.ZipInfo(name), data)


def verify_signature(manifest, artifact):
    with zipfile.ZipFile(artifact) as archive:
        payload = archive.read(f"Payload/Fixture.app/{artifact.suffix[1:]}")
        signature = archive.read("TestSignature")
    expected = hmac.digest(KEY, manifest.read_bytes() + payload, "sha256")
    emit({"valid": hmac.compare_digest(signature, expected), "fingerprint": sha(KEY)})


def verify_source(source, manifest):
    checked = json.loads(manifest.read_bytes())
    payload = (source / "app.txt").read_bytes()
    if b"FAIL TEST" in payload:
        sys.exit(1)
    emit({"outcome": "passed", "exitCode": 0, "commit": checked["commit"], "tree": checked["tree"],
          "tests": 2, "reportSha256": sha(b"fixture assertions passed\0" + payload)})


def distribute(command, manifest, artifact=None):
    checked = json.loads(manifest.read_bytes())
    if checked.get("mode") != "sandbox":
        sys.exit("fixture adapter requires sandbox mode")
    key = checked["key"]
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        sys.exit(1)
    record = LEDGER / key
    if record.is_file():
        emit(json.loads(record.read_bytes()))
    elif command == "observe":
        emit({"state": "absent", "key": key})
    else:
        if checked["stage"] == "upload" and (ROOT / "undispatched-upload").is_file():
            sys.exit(75)
        if sha(artifact.read_bytes()) != checked["sha256"]:
            sys.exit(1)
        if checked["stage"] != "upload" and not (LEDGER / checked["previousKey"]).is_file():
            sys.exit(1)
        result = {"state": "succeeded", "key": key, "receipt": "local-fixture-" + key}
        with record.open("x") as out:
            json.dump(result, out)
            out.flush()
            os.fsync(out.fileno())
        with (LEDGER / "submissions").open("a") as out:
            out.write(checked["stage"] + "\n")
        if checked["stage"] == "upload" and (ROOT / "ambiguous-upload").is_file():
            print("ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", file=sys.stderr)
            sys.exit(75)
        emit(result)


if __name__ == "__main__":
    operation, *inputs = sys.argv[1:]
    inputs = [Path(value) for value in inputs]
    if operation == "build":
        build(*inputs)
    elif operation == "verify":
        if inputs[0].is_dir():
            verify_source(*inputs)
        else:
            verify_signature(*inputs)
    elif operation in ("observe", "submit", "retry"):
        distribute(operation, *inputs)
    else:
        sys.exit(2)
