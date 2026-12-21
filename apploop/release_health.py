"""Evaluate post-publication evidence without contacting a store."""

from datetime import datetime, timedelta
from decimal import Decimal
import math
import re


_IDENTITY = {"platform", "appId", "version", "build"}
_METRICS = ("launch", "crash", "anr", "criticalPath")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
_MARKET = re.compile(r"[A-Z]{2}")
_MAX_SAMPLES = 2**53 - 1
_MAX_REPRO_SIGNALS = 24


def _object(value, required, optional, path):
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - optional:
        raise ValueError(f"Invalid fields at {path}")
    return value


def _literal(value, choices, path):
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"Invalid value at {path}")
    return value


def _integer(value, low, high, path):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Invalid integer at {path}")
    return value


def _parse_timestamp(value, path):
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise ValueError(f"Expected a UTC timestamp at {path}")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"Invalid timestamp at {path}") from None


def _identity(document, path):
    platform = _literal(document["platform"], ("ios", "android"), f"{path}.platform")
    values = [platform]
    for key in ("appId", "version", "build"):
        value = document[key]
        if not isinstance(value, str) or not value.strip() or len(value) > 256 or not value.isprintable():
            raise ValueError(f"Invalid identifier at {path}.{key}")
        values.append(value)
    return tuple(values)


def _thresholds(value, platform):
    required = {"launch", "crash", "criticalPath"}
    if platform == "android":
        required.add("anr")
    _object(value, required, {"anr"}, "policy.metrics")
    result = {}
    for metric in _METRICS:
        if metric not in value:
            continue
        path = f"policy.metrics.{metric}"
        threshold = _object(value[metric], {"minSamples", "maxAnomalyRate"}, set(), path)
        minimum = _integer(threshold["minSamples"], 1, _MAX_SAMPLES, f"{path}.minSamples")
        maximum = threshold["maxAnomalyRate"]
        if type(maximum) not in (int, float) or not 0 <= maximum <= 1 or not math.isfinite(maximum):
            raise ValueError(f"Invalid anomaly rate at {path}.maxAnomalyRate")
        result[metric] = (minimum, Decimal(str(maximum)))
    return result


def _status(value, good, bad, unknown_reason):
    if unknown_reason:
        return {"status": "unknown", "reason": unknown_reason}
    if value == "unknown":
        return {"status": "unknown", "reason": "missing"}
    return {"status": good if value == good else bad}


def _metric(value, path, threshold, published, deadline, observed, now, freshness, stale):
    _object(value, {"samples", "anomalies", "windowStart", "windowEnd"}, set(), path)
    samples = _integer(value["samples"], 0, _MAX_SAMPLES, f"{path}.samples")
    anomalies = _integer(value["anomalies"], 0, samples, f"{path}.anomalies")
    start = _parse_timestamp(value["windowStart"], f"{path}.windowStart")
    end = _parse_timestamp(value["windowEnd"], f"{path}.windowEnd")
    if end <= start or end > observed:
        raise ValueError(f"Invalid evidence window at {path}")
    if start < published or end > deadline:
        return {"status": "unknown", "reason": "outsideObservationWindow"}
    if stale or now - end > freshness:
        return {"status": "unknown", "reason": "stale"}
    minimum, maximum = threshold
    if samples < minimum:
        return {"status": "unknown", "reason": "insufficientSamples"}
    anomalous = anomalies > maximum * samples
    if not anomalous and (start != published or end != deadline):
        return {"status": "unknown", "reason": "incompleteObservationWindow"}
    return {
        "status": "anomalous" if anomalous else "healthy",
        "samples": samples,
        "anomalies": anomalies,
        "anomalyRate": anomalies / samples,
    }


def _aggregate(statuses, positive, negative):
    statuses = set(statuses)
    if negative in statuses:
        return negative
    return positive if statuses == {positive} else "unknown"


def _market_observation(value, market, thresholds, timing, stale):
    path = f"observation.markets.{market}"
    _object(value, set(), {"availability", "installedSmoke", "metrics"}, path)
    availability = _literal(value.get("availability", "unknown"), ("available", "unavailable", "unknown"),
                            f"{path}.availability")
    smoke = _literal(value.get("installedSmoke", "unknown"), ("passed", "failed", "unknown"),
                     f"{path}.installedSmoke")
    metrics = _object(value.get("metrics", {}), set(), set(thresholds), f"{path}.metrics")
    if timing is None and metrics:
        raise ValueError(f"Metric evidence requires publication at {path}.metrics")
    unknown_reason = "awaitingPublication" if timing is None else "stale" if stale else None
    details = {}
    for metric, threshold in thresholds.items():
        if metric in metrics:
            details[metric] = _metric(metrics[metric], f"{path}.metrics.{metric}", threshold, *timing, stale)
        else:
            details[metric] = {"status": "unknown", "reason": unknown_reason or "missing"}
    return {
        "availability": _status(availability, "available", "unavailable", unknown_reason),
        "installedSmoke": _status(smoke, "passed", "failed", unknown_reason),
        "health": _aggregate((value["status"] for value in details.values()), "healthy", "anomalous"),
        "metrics": details,
    }


def _reproduction_task(review, markets):
    signals = []
    if review == "rejected":
        signals.append({"check": "review", "status": "rejected"})
    for market, evidence in markets.items():
        for key, failure in (("availability", "unavailable"), ("installedSmoke", "failed")):
            if evidence[key]["status"] == failure:
                signals.append({"market": market, "check": key, "status": failure})
        for metric, result in evidence["metrics"].items():
            if result["status"] == "anomalous":
                signals.append({"market": market, "check": metric, "status": "anomalous"})
    if not signals:
        return None
    return {
        "action": "reproducePublicReleaseFailure",
        "signals": signals[:_MAX_REPRO_SIGNALS],
        "omittedSignals": max(0, len(signals) - _MAX_REPRO_SIGNALS),
    }


def evaluate(policy, observation, *, now=None):
    """Return independent release states for a policy and its exact release cohort.

    Pass a trusted UTC datetime when evaluating live evidence. Omit it to replay
    a historical observation relative to its recorded time.
    """
    _object(policy, _IDENTITY | {"markets", "observationHours", "metrics"}, {"maxEvidenceAgeHours"}, "policy")
    _object(observation, _IDENTITY | {"observedAt"}, {"publishedAt", "review", "markets"}, "observation")
    identity = _identity(policy, "policy")
    if identity != _identity(observation, "observation"):
        raise ValueError("Release identity does not match the policy")
    markets = policy["markets"]
    if (not isinstance(markets, list) or not 1 <= len(markets) <= 250
            or any(not isinstance(market, str) or not _MARKET.fullmatch(market) for market in markets)
            or len(set(markets)) != len(markets)):
        raise ValueError("Invalid or duplicate market at policy.markets")
    hours = _integer(policy["observationHours"], 1, 8760, "policy.observationHours")
    freshness = timedelta(hours=_integer(policy.get("maxEvidenceAgeHours", hours), 1, 8760,
                                         "policy.maxEvidenceAgeHours"))
    thresholds = _thresholds(policy["metrics"], identity[0])
    observed = _parse_timestamp(observation["observedAt"], "observation.observedAt")
    if now is None:
        now = observed
    if not isinstance(now, datetime) or now.utcoffset() != timedelta(0):
        raise ValueError("Evaluation time must be a UTC datetime")
    if observed > now:
        raise ValueError("Observed time exceeds evaluation time")
    deadline = None
    timing = None
    if "publishedAt" in observation:
        published = _parse_timestamp(observation["publishedAt"], "observation.publishedAt")
        if published > observed:
            raise ValueError("Observed time precedes publication")
        try:
            deadline = published + timedelta(hours=hours)
        except OverflowError:
            raise ValueError("Observation period exceeds the supported timestamp range") from None
        timing = (published, deadline, observed, now, freshness)
    stale = now - observed > freshness
    review = _literal(observation.get("review", "unknown"), ("approved", "pending", "rejected", "unknown"),
                      "observation.review")
    if stale:
        review = "unknown"
    evidence = _object(observation.get("markets", {}), set(), set(markets), "observation.markets")
    markets = {
        market: _market_observation(evidence.get(market, {}), market, thresholds, timing, stale)
        for market in sorted(markets)
    }
    available = _aggregate((market["availability"]["status"] for market in markets.values()),
                           "available", "unavailable")
    smoke = _aggregate((market["installedSmoke"]["status"] for market in markets.values()), "passed", "failed")
    health = _aggregate((market["health"] for market in markets.values()), "healthy", "anomalous")
    task = _reproduction_task(review, markets)
    return {
        "review": review,
        "availability": available,
        "installedSmoke": smoke,
        "health": health,
        "pause": task is not None,
        "proceed": deadline is not None and observed >= deadline and (review, available, smoke, health) ==
                   ("approved", "available", "passed", "healthy"),
        "monitoringUntil": deadline.isoformat().replace("+00:00", "Z") if deadline else None,
        "markets": markets,
        "reproTask": task,
    }
