from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest

from apploop.release_health import evaluate


_EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "release-health"
_NOW = datetime(2026, 12, 21, 13, tzinfo=timezone.utc)


class ReleaseHealthTests(unittest.TestCase):
    def setUp(self):
        self.policy = json.loads((_EXAMPLES / "policy.json").read_text())
        self.observation = json.loads((_EXAMPLES / "observation.json").read_text())

    def test_independent_states_and_redacted_reproduction(self):
        result = evaluate(self.policy, self.observation, now=_NOW)
        self.assertEqual(
            tuple(result[key] for key in ("review", "availability", "installedSmoke", "health")),
            ("approved", "available", "unknown", "anomalous"),
        )
        self.assertEqual(result["markets"]["US"]["metrics"]["criticalPath"],
                         {"status": "unknown", "reason": "insufficientSamples"})
        self.assertEqual(result["markets"]["CA"]["metrics"]["anr"],
                         {"status": "unknown", "reason": "missing"})
        self.assertTrue(result["pause"])
        self.assertFalse(result["proceed"])
        self.assertEqual(result["reproTask"], {
            "action": "reproducePublicReleaseFailure",
            "signals": [{"market": "US", "check": "crash", "status": "anomalous"}],
            "omittedSignals": 0,
        })

    def test_proceed_requires_a_complete_observation_and_all_markets(self):
        us = self.observation["markets"]["US"]
        us["metrics"]["crash"]["anomalies"] = 2
        us["metrics"]["criticalPath"]["samples"] = 50
        self.assertFalse(evaluate(self.policy, self.observation, now=_NOW)["proceed"])
        self.observation["markets"]["CA"] = deepcopy(us)
        result = evaluate(self.policy, self.observation, now=_NOW)
        self.assertEqual(result["health"], "healthy")
        self.assertEqual(result["monitoringUntil"], "2026-12-21T12:00:00Z")
        self.assertTrue(result["proceed"])
        self.assertFalse(result["pause"])
        for market in self.observation["markets"].values():
            for metric in market["metrics"].values():
                metric["windowEnd"] = "2026-12-21T10:00:00Z"
        self.observation["observedAt"] = "2026-12-21T11:00:00Z"
        result = evaluate(self.policy, self.observation, now=_NOW)
        self.assertEqual(result["health"], "unknown")
        self.assertEqual(result["markets"]["CA"]["metrics"]["crash"]["reason"], "incompleteObservationWindow")
        self.assertFalse(result["proceed"])

    def test_prepublication_review_with_no_metric_evidence(self):
        self.observation.pop("publishedAt")
        with self.assertRaisesRegex(ValueError, "requires publication"):
            evaluate(self.policy, self.observation, now=_NOW)
        self.observation.pop("markets")
        for review in ("pending", "rejected"):
            self.observation["review"] = review
            result = evaluate(self.policy, self.observation, now=_NOW)
            self.assertEqual(result["review"], review)
            self.assertIsNone(result["monitoringUntil"])
            for check in ("availability", "installedSmoke", "health"):
                self.assertEqual(result[check], "unknown")
            self.assertFalse(result["proceed"])

    def test_partial_window_anomaly_pauses(self):
        self.observation["markets"]["US"]["metrics"]["crash"]["windowStart"] = "2026-12-20T13:00:00Z"
        result = evaluate(self.policy, self.observation, now=_NOW)
        self.assertEqual(result["health"], "anomalous")
        self.assertTrue(result["pause"])

    def test_stale_observation_and_stale_metric_in_fresh_observation(self):
        stale_now = _NOW + timedelta(hours=13)
        result = evaluate(self.policy, self.observation, now=stale_now)
        for key in ("review", "availability", "installedSmoke", "health"):
            self.assertEqual(result[key], "unknown")
        self.assertFalse(result["proceed"])
        self.observation["observedAt"] = "2026-12-22T02:00:00Z"
        result = evaluate(self.policy, self.observation, now=stale_now)
        self.assertEqual(result["review"], "approved")
        self.assertEqual(result["markets"]["US"]["metrics"]["crash"], {"status": "unknown", "reason": "stale"})

    def test_metrics_must_match_publication_window(self):
        metrics = self.observation["markets"]["US"]["metrics"]
        metrics["crash"]["windowStart"] = "2026-12-20T11:00:00Z"
        metrics["anr"]["windowEnd"] = "2026-12-21T13:00:00Z"
        result = evaluate(self.policy, self.observation, now=_NOW)
        for metric in ("crash", "anr"):
            self.assertEqual(result["markets"]["US"]["metrics"][metric],
                             {"status": "unknown", "reason": "outsideObservationWindow"})
        self.assertEqual(result["health"], "unknown")

    def test_future_observation_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Observed time"):
            evaluate(self.policy, self.observation, now=_NOW - timedelta(seconds=1))

    def test_release_identity_or_extra_market_is_rejected(self):
        for key in ("platform", "appId", "version", "build"):
            wrong = dict(self.observation, **{key: "ios" if key == "platform" else "different"})
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Release identity"):
                evaluate(self.policy, wrong, now=_NOW)
        self.observation["markets"]["GB"] = {}
        with self.assertRaisesRegex(ValueError, "observation.markets"):
            evaluate(self.policy, self.observation, now=_NOW)

    def test_rejects_bad_counts_unknown_fields_and_missing_required_metrics(self):
        metrics = self.observation["markets"]["US"]["metrics"]
        crash = metrics["crash"]
        for value in (None, dict(crash, samples=True), dict(crash, anomalies=201),
                      dict(crash, stackTrace="sensitive"),
                      dict(crash, windowEnd="2026-12-21T13:00:01Z")):
            metrics["crash"] = value
            with self.assertRaises(ValueError):
                evaluate(self.policy, self.observation, now=_NOW)
        metrics["crash"] = crash
        self.policy["metrics"].pop("anr")
        with self.assertRaises(ValueError):
            evaluate(self.policy, self.observation, now=_NOW)

    def test_result_preserves_unavailable_and_smoke_failure(self):
        self.observation["review"] = "pending"
        self.observation["markets"]["CA"] = {"availability": "unavailable", "installedSmoke": "failed"}
        result = evaluate(self.policy, self.observation, now=_NOW)
        self.assertEqual(result["review"], "pending")
        self.assertEqual(result["availability"], "unavailable")
        self.assertEqual(result["installedSmoke"], "failed")
        self.assertTrue(result["pause"])

    def test_reproduction_signals_are_bounded(self):
        self.policy["markets"] = ["A" + character for character in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
        self.observation["markets"] = {
            market: {"availability": "unavailable"} for market in self.policy["markets"]
        }
        result = evaluate(self.policy, self.observation, now=_NOW)
        self.assertEqual(len(result["reproTask"]["signals"]), 24)
        self.assertEqual(result["reproTask"]["omittedSignals"], 2)


if __name__ == "__main__":
    unittest.main()
