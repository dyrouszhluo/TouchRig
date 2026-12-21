"""Validate the bounded production candidate manifest used by delivery."""

from .delivery_support import DIGEST

REQUIRED_PROOFS = frozenset(("scenario", "journey", "physical", "release"))
MAX_EVIDENCE_AGE = 7 * 24 * 60 * 60
IDENTITY = ("deliveryId", "commit", "tree", "profileDigest", "buildConfiguration")
MANIFEST_FIELDS = {*IDENTITY, "version", "verificationId", "policySha256", "verifiedAt", "expiresAt", "proofs"}
FAILURE_CODES = frozenset(("APP_CRASHED", "APP_EXITED", "APP_BUILD_FAILED", "BUILD_FAILED",
                           "UI_ASSERTION", "CLEANUP_FAILED", "MISSING_CAPABILITY",
                           "VERIFICATION_FAILED"))


def is_digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def valid_manifest(candidate, state, *, now, request_id=None, started=None):
    if (not isinstance(candidate, dict) or candidate.keys() != MANIFEST_FIELDS
            or type(candidate["version"]) is not int or candidate["version"] != 1):
        return False
    if not all(key in state and candidate.get(key) == state[key] for key in IDENTITY):
        return False
    policy = candidate.get("policySha256")
    if not is_digest(policy) or policy != state.get("candidatePolicySha256"):
        return False
    verification_id = candidate.get("verificationId")
    if not is_digest(verification_id) or request_id is not None and verification_id != request_id:
        return False
    verified, expires = candidate.get("verifiedAt"), candidate.get("expiresAt")
    if (type(verified) is not int or type(expires) is not int
            or not 0 <= verified <= now < expires <= verified + MAX_EVIDENCE_AGE
            or started is not None and verified < started):
        return False
    proofs = candidate.get("proofs")
    if not isinstance(proofs, dict) or not REQUIRED_PROOFS <= proofs.keys() <= (REQUIRED_PROOFS | {"runner"}):
        return False
    return all(isinstance(proof, dict) and set(proof) == {"reportSha256", "checks"}
               and is_digest(proof["reportSha256"]) and type(proof["checks"]) is int
               and 1 <= proof["checks"] <= 10000000 for proof in proofs.values())
