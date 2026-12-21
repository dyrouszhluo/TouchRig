"""Exercise the observer protocol across an actual process boundary with offline data."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apploop import delivery
from apploop.delivery_support import write_json
from apploop.extension_api import Fault


OBSERVER = """#!/usr/bin/python3
import datetime, hashlib, json, pathlib, sys
assert sys.argv[1] == "observe"
raw = pathlib.Path(sys.argv[2]).read_bytes()
request = json.loads(raw)
p = request["policy"]
now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
stamp = lambda hours: (now - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
counts = {k:dict(samples=100, anomalies=0, windowStart=stamp(25), windowEnd=stamp(1)) for k in p["metrics"]}
counts["crash"]["anomalies"] = 12
data = {k:p[k] for k in ("platform","appId","version","build")}
data.update(publishedAt=stamp(25), observedAt=stamp(0), review="approved", markets={
    "US":dict(availability="available", installedSmoke="passed", metrics=counts)})
print(json.dumps(dict(requestSha256=hashlib.sha256(raw).hexdigest(), observation=data)))
"""


class ObservationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.observer = self.home / "observer"
        self.observer.write_text(OBSERVER)
        self.observer.chmod(0o700)
        self.profile = dict(observer=str(self.observer), fingerprint="b"*64, mode="production",
                            timeout=15, healthPolicy=dict(markets=["US"], observationHours=24,
                            metrics={k:dict(minSamples=50, maxAnomalyRate=0.05)
                                     for k in ("launch", "crash", "criticalPath")}))
        self.delivery_id = "a"*64
        self.path = self.home / "delivery" / self.delivery_id / "state.json"
        self.path.parent.mkdir(parents=True)
        self.path.parent.parent.chmod(0o700)
        target = dict(buildId="123", groupId="beta", certificateSha256="f"*64,
                      version="1.2", build="52", bundleId="io.example.app", destination="test",
                      artifactSha256="c"*64, betaReceiptSha256="d"*64)
        self.state = dict(deliveryId=self.delivery_id, profile="fixture", profileDigest="b"*64,
                          platform="ios", bundleId="io.example.app", commit="a"*40, mode="production",
                          destination="test", completed=dict(sign=dict(sha256="c"*64, certificateSha256="f"*64),
                          beta=dict(receiptSha256="d"*64), publish=dict(receiptSha256="e"*64, target=target)))

    def call(self):
        write_json(self.path, self.state)
        with patch.object(delivery, "load_profile", return_value=self.profile):
            result = delivery.handle("delivery_observe", {"deliveryId":self.delivery_id}, self.home, self.home)
        self.assertEqual(json.loads(self.path.read_bytes()), self.state)
        return result

    def test_anomaly_links_original_commit_and_receipt(self):
        for platform in ("ios", "android"):
            if platform == "android":
                self.state["platform"] = platform
                target = self.state["completed"]["publish"]["target"]
                for key in ("buildId", "groupId", "version", "build"):
                    del target[key]
                target.update(versionCode=52, track="internal", installedCertificateSha256="1"*64)
                self.profile["healthPolicy"]["metrics"]["anr"] = dict(minSamples=50, maxAnomalyRate=0.05)
            result = self.call()
            self.assertTrue(result["pause"])
            self.assertFalse(result["proceed"])
            self.assertEqual(result["health"], "anomalous")
            self.assertEqual(result["reproTask"]["provenance"]["commit"], "a"*40)
            self.assertEqual(result["receiptSha256"], "e"*64)

    def test_cross_release_and_wrong_version_rejected(self):
        for injection in ('raw += b"x"', 'data["build"] = "51"'):
            self.observer.write_text(OBSERVER.replace("print(json", injection+"\nprint(json"))
            with self.assertRaises(Fault) as error:
                self.call()
            self.assertEqual(error.exception.code, "DELIVERY_OBSERVER")

    def test_no_receipt_or_changed_artifact_does_not_run(self):
        self.observer.unlink()
        self.state["completed"]["sign"]["sha256"] = "f"*64
        with self.assertRaises(Fault) as error:
            self.call()
        self.assertEqual(error.exception.code, "DELIVERY_OBSERVATION_REQUIRED")
        del self.state["completed"]["publish"]
        with self.assertRaises(Fault) as error:
            self.call()
        self.assertEqual(error.exception.code, "DELIVERY_OBSERVATION_REQUIRED")

    def test_late_receipt_after_approval_and_proof_expire_keeps_original_target(self):
        from apploop.delivery_support import sha
        state = self.state
        state.update(approvals={}, verification={"evidenceSha256": "8"*64}, tree="a"*40)
        completed = state["completed"]
        target = completed.pop("publish")["target"]
        artifact = self.path.parent / "release.ipa"
        artifact.write_bytes(b"offline")
        target["artifactSha256"] = sha(artifact.read_bytes())
        completed["sign"].update(artifact=artifact.name, sha256=target["artifactSha256"])
        completed["upload"] = {"receiptSha256":"7"*64}
        key = delivery._operation_key(state, "publish")
        journal = self.home / "delivery" / "operations" / (key+".json")
        journal.parent.mkdir()
        write_json(journal, dict(key=key, attempted=True, dispatches=1,
                                 publishEvidence=dict(sha256="9"*64, expiresAt=1, target=target)))
        write_json(self.path, state)
        distributor = self.home / "distributor"
        distributor.write_text("""#!/usr/bin/python3
import sys, json
assert sys.argv[1] == "observe"
request = json.load(open(sys.argv[2]))
assert "publishEvidence" not in request
print(json.dumps(dict(key=request["key"], state="succeeded", receipt="late")))
""")
        distributor.chmod(0o700)
        self.profile["distributor"] = str(distributor)
        with patch.object(delivery, "load_profile", return_value=self.profile):
            def invoke(op, **kw):
                return delivery.handle("delivery_"+op, dict(deliveryId=self.delivery_id, **kw), self.home, self.home)
            self.assertEqual(invoke("status")["stages"]["publish"]["status"], "reconcile")
            stage = invoke("reconcile", stage="publish")["stages"]["publish"]
            self.assertEqual(stage["publishProofSha256"], "9"*64)
            self.assertEqual(stage["target"], target)
            self.assertEqual(stage["receiptSha256"], sha(b"late"))
            self.assertEqual(invoke("observe")["health"], "anomalous")
            self.assertEqual(json.loads(journal.read_bytes())["dispatches"], 1)
