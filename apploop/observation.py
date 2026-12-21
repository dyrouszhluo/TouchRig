"""Read-only release observations bound to one confirmed distribution receipt."""

import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .delivery_support import (
    DIGEST, adapter_command, decode, encode, environment, fail, sha, write_json,
)


def observe(profile, state):
    from .release_health import evaluate
    from .publish_proof import valid_target

    completed = state["completed"]
    published = completed.get("publish", {})
    target = published.get("target")
    receipt = published.get("receiptSha256")
    signed = completed.get("sign", {})
    bound = {"bundleId": state["bundleId"], "destination": state["destination"],
             "platform": state["platform"], "artifactSha256": signed.get("sha256"),
             "certificateSha256": signed.get("certificateSha256"),
             "betaReceiptSha256": completed.get("beta", {}).get("receiptSha256")}
    if (state["mode"] != "production" or not isinstance(receipt, str)
            or not DIGEST.fullmatch(receipt) or not valid_target(target, bound)):
        fail("DELIVERY_OBSERVATION_REQUIRED", "A confirmed production submission with a verified target is required.", 3)
    policy = profile.get("healthPolicy")
    if not profile.get("observer") or not isinstance(policy, dict):
        fail("DELIVERY_CONFIG", "Configure a trusted read-only observer and health policy before planning.", 2)
    if state["platform"] == "android":
        version = build = str(target["versionCode"])
    else:
        version, build = target["version"], target["build"]
    policy = {**policy, "platform": state["platform"], "appId": state["bundleId"],
              "version": version, "build": build}
    request = {"deliveryId": state["deliveryId"], "receiptSha256": receipt,
               "target": target, "policy": policy}
    with tempfile.TemporaryDirectory(prefix="observation-") as temp:
        work = Path(temp)
        path = work / "request.json"
        write_json(path, request)
        raw = adapter_command(profile, [profile["observer"], "observe", str(path)], work,
                              "DELIVERY_OBSERVER", env=environment(work), limit=262144)
    response = decode(raw, "DELIVERY_OBSERVER")
    if response.get("requestSha256") != sha(encode(request)):
        fail("DELIVERY_OBSERVER", "The observer did not confirm this release and policy.")
    try:
        result = evaluate(policy, response.get("observation"), now=datetime.now(timezone.utc))
    except (ValueError, TypeError, OverflowError, KeyError):
        fail("DELIVERY_OBSERVER", "Invalid or mismatched release observation.")
    provenance = {"deliveryId": state["deliveryId"], "commit": state["commit"],
                  "receiptSha256": receipt, "artifactSha256": target["artifactSha256"]}
    if result["reproTask"]:
        result["reproTask"]["provenance"] = provenance
    return {**provenance, **result}
