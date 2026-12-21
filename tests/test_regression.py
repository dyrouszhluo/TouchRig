import copy
import hashlib
import json
import unittest

from apploop.regression import compare


def digest(value):
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def fixtures():
    semantics = "a" * 64
    policy = "xcuitest"
    spec = digest(["apploop-smoke-spec", 1, semantics, 3, policy])
    acceptance = {"version": 1, "semanticsDigest": semantics, "specDigest": spec,
                  "expectedAssertions": 3, "driverPolicy": policy}
    assertions = [
        {"assertionId": digest(["apploop-smoke-assertion", 1, spec, step]),
         "step": step, "driver": "xcuitest", "passed": True, "name": "private UI text"}
        for step in range(3)
    ]
    parent = {"runId": "1" * 32, "requestId": "request-A", "scenario": "lesson",
              "variant": "default", "fresh": True, "outcome": "failed", "exitCode": 1,
              "cleanup": "complete", "failure": {"code": "ui_assertion", "step": 1,
                                                  "message": "private failure"},
              "acceptance": acceptance,
              "provenance": {"version": 1, "status": "measured", "configuration": "Debug-iphonesimulator",
                             "dataBaseline": "disposable-empty", "sourceDigest": "b" * 64, "appDigest": "c" * 64,
                             "envFingerprint": "d" * 64},
              "assertions": copy.deepcopy(assertions[:2])}
    parent["assertions"][1]["passed"] = False
    current = copy.deepcopy(parent)
    current.update(runId="2" * 32, requestId="request-C", parentRun=parent["runId"],
                   outcome="passed", exitCode=0, failure=None, assertions=assertions)
    current["provenance"].update(sourceDigest="e" * 64, appDigest="f" * 64)
    return parent, current


class RegressionTests(unittest.TestCase):
    def test_abc(self):
        a, c = fixtures()
        b = copy.deepcopy(c)
        b["acceptance"]["semanticsDigest"] = "9" * 64
        self.assertFalse(compare(a, b)["regressionCleared"])
        self.assertEqual(compare(a, c), {"regressionCleared": True,
                                       "reason": "REGRESSION_CLEARED", "suspectedFlaky": False})

    def test_identity_and_replay(self):
        a, c = fixtures()
        self.assertEqual(compare(a, c, replayed=True)["reason"], "REPLAYED")
        for key, value in (("runId", a["runId"]), ("requestId", a["requestId"]),
                           ("parentRun", "3" * 32), ("fresh", False), ("variant", "other"),
                           ("runId", "secret")):
            with self.subTest(key=key):
                bad = copy.deepcopy(c)
                bad[key] = value
                self.assertFalse(compare(a, bad)["regressionCleared"])

    def test_execution_and_completeness(self):
        a, c = fixtures()
        for mutate in (
            lambda r: r["assertions"].pop(),
            lambda r: r["assertions"].reverse(),
            lambda r: r["assertions"][1].update(assertionId="9" * 64),
            lambda r: r["assertions"][1].update(driver="in-process"),
            lambda r: r["assertions"][1].update(step=True),
            lambda r: r["assertions"][2].update(passed=False),
            lambda r: r["assertions"][2].pop("assertionId"),
            lambda r: r["assertions"][2].update(assertionId="1" * 64),
            lambda r: r.update(replayed=True),
            lambda r: r["provenance"].update(status="unavailable"),
            lambda r: r["provenance"].update(dataBaseline="different"),
            lambda r: r.update(assertions=[None]),
            lambda r: r.update(cleanup="failed"),
            lambda r: r.update(exitCode=4),
            lambda r: r.update(outcome="error", failure={"code": "timeout"}),
            lambda r: r.pop("acceptance"),
            lambda r: r.pop("provenance"),
            lambda r: r["acceptance"].update(expectedAssertions=True),
            lambda r: r["provenance"].update(envFingerprint="bad"),
            lambda r: r.update(scenario="different"),
        ):
            with self.subTest(mutate=mutate):
                bad = copy.deepcopy(c)
                mutate(bad)
                self.assertFalse(compare(a, bad)["regressionCleared"])

    def test_baseline_must_be_ui_failure(self):
        a, c = fixtures()
        for mutate in (
            lambda r: r["failure"].update(code="timeout"),
            lambda r: r["failure"].update(step=0),
            lambda r: r["assertions"][0].update(passed=False),
            lambda r: r["assertions"][1].update(passed=True),
            lambda r: r.update(cleanup="failed"),
            lambda r: r.update(exitCode=4),
            lambda r: r.pop("failure"),
        ):
            bad = copy.deepcopy(a)
            mutate(bad)
            self.assertFalse(compare(bad, c)["regressionCleared"])

    def test_change_evidence_and_no_leaks(self):
        a, c = fixtures()
        c["provenance"]["sourceDigest"] = a["provenance"]["sourceDigest"]
        verdict = compare(a, c)
        self.assertEqual(verdict["reason"], "RERUN_PASSED")
        self.assertTrue(verdict["suspectedFlaky"])
        c["provenance"]["sourceDigest"] = "e" * 64
        c["provenance"]["appDigest"] = a["provenance"]["appDigest"]
        self.assertEqual(compare(a, c)["reason"], "APP_UNCHANGED")
        a["failure"]["code"] = "private secret"
        self.assertNotIn("private", json.dumps(compare(a, c)))

    def test_malformed_values(self):
        a, c = fixtures()
        for value in (None, [], {}, 0, False, "legacy"):
            self.assertFalse(compare(value, c)["regressionCleared"])
            self.assertFalse(compare(a, value)["regressionCleared"])
        for key in ("acceptance", "provenance", "assertions", "failure"):
            for value in (None, [], {}, False, "private"):
                if key == "failure" and value is None:
                    continue  # Explicitly null is the valid success value.
                bad = copy.deepcopy(c)
                bad[key] = value
                self.assertFalse(compare(a, bad)["regressionCleared"])


if __name__ == "__main__":
    unittest.main()
