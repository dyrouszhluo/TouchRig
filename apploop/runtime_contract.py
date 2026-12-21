"""Shared, data-only RuntimeKit and virtual GATT wire contract.

A project registers symbols in its Debug build. The host independently projects
replies before returning them to an agent or caching a retry receipt.
"""
import re

from .session_protocol import SessionError, invalid

OPERATIONS = {
    "runtime": ("inspect", "perform", "mock", "reset"),
    "gatt": ("inspect", "advertise", "scan", "connect", "read", "write",
             "subscribe", "notify", "disconnect", "reset"),
}
ENDPOINTS = ("success", "http-500", "timeout")
CHARACTERISTICS = ("2A37", "FFF1")
_STATES = ("idle", "advertising", "scanned", "connected")
_SYMBOL = re.compile(r"[A-Za-z0-9._-]{1,64}")
_TRACE_ID = re.compile(r"[0-9a-f]{32}")
_SENSITIVE = re.compile(
    r"password|passcode|passwd|credential|secret|bearer|token|cookie|authorization|"
    r"sessionid|e-?mail|phone|privatekey|api[-_]?key|accountid|userid|header|payload", re.I)


def _safe(value):
    return (type(value) is str and _SYMBOL.fullmatch(value) is not None
            and not _SENSITIVE.search(value) and not re.fullmatch(r"[0-9a-fA-F]{24,}", value))


def _byte(value):
    return type(value) is int and 0 <= value <= 255


def validate_params(channel, operation, params):
    if channel not in OPERATIONS or operation not in OPERATIONS[channel]:
        raise invalid("operation")
    if type(params) is not dict:
        raise invalid("params")
    if channel == "runtime" and operation == "perform":
        fields = params.get("args", {})
        if (set(params) <= {"name", "args"} and _safe(params.get("name"))
                and type(fields) is dict and len(fields) <= 16
                and all(_safe(k) and _safe(v) for k, v in fields.items())):
            return params
    elif channel == "runtime" and operation == "mock":
        if (set(params) == {"endpoint", "outcome"} and _safe(params["endpoint"])
                and params["outcome"] in (*ENDPOINTS, "clear")):
            return params
    elif channel == "gatt" and operation in ("read", "write", "subscribe", "notify"):
        if (params.get("characteristic") in CHARACTERISTICS
                and set(params) <= {"characteristic", "value"}
                and ("value" not in params or operation in ("write", "notify") and _byte(params["value"]))
                and (operation != "write" or "value" in params)):
            return params
    elif not params:
        return {}
    raise invalid("params")


def _require(valid):
    if not valid:
        raise SessionError("INVALID_SNAPSHOT", "The app returned an invalid Debug SDK snapshot.", 4)


def _count(value):
    return type(value) is int and 0 <= value < 2**53


def _fields(raw):
    _require(type(raw) is dict and len(raw) <= 64)
    return {key: value for key, value in raw.items() if _safe(key) and
            (type(value) is bool or type(value) is int and abs(value) < 2**53 or _safe(value))}


def _runtime(raw):
    login = raw.get("login")
    _require(type(login) is dict and login.get("status") in ("signed-out", "signed-in", "expired", "unknown"))
    alias, route = login.get("alias"), raw.get("route")
    network, logs, actions = raw.get("network"), raw.get("logs"), raw.get("actions")
    _require(type(network) is dict and len(network) <= 64 and type(logs) is list
             and len(logs) <= 100 and type(actions) is list and len(actions) <= 128)
    result = {"login": {"status": login["status"], "alias": alias if _safe(alias) else None},
              "route": route if _safe(route) else None, "storage": _fields(raw.get("storage")),
              "actions": [action for action in actions if _safe(action)], "network": {}, "logs": []}
    for key, entry in network.items():
        _require(type(entry) is dict and entry.get("outcome") in (None, *ENDPOINTS)
                 and _count(entry.get("hits")) and _count(entry.get("misses")))
        if _safe(key):
            result["network"][key] = {k: entry.get(k) for k in ("outcome", "hits", "misses")}
    last = -1
    for row in logs:
        _require(type(row) is dict and _count(row.get("sequence")) and row["sequence"] > last
                 and row.get("level") in ("info", "warning", "error"))
        last = row["sequence"]
        if _safe(row.get("event")):
            log = {"sequence": last, "level": row["level"], "event": row["event"],
                   "fields": _fields(row.get("fields"))}
            trace_id = row.get("traceId")
            if type(trace_id) is str and _TRACE_ID.fullmatch(trace_id):
                log["traceId"] = trace_id
            result["logs"].append(log)
    return result


def _gatt(raw):
    chars, events = raw.get("characteristics"), raw.get("events")
    _require(raw.get("state") in _STATES and type(chars) is dict and set(chars) == set(CHARACTERISTICS)
             and type(events) is list and len(events) <= 32)
    result = {"state": raw["state"], "characteristics": {}, "events": []}
    for key, item in chars.items():
        _require(type(item) is dict and _byte(item.get("value")) and type(item.get("subscribed")) is bool
                 and type(item.get("properties")) is list and len(item["properties"]) <= 3
                 and all(x in ("read", "write", "notify") for x in item["properties"]))
        result["characteristics"][key] = {
            "name": "echo" if key == "FFF1" else "heart_rate", "value": item["value"],
            "subscribed": item["subscribed"], "properties": item["properties"],
        }
    for row in events:
        _require(type(row) is dict and _count(row.get("seq")) and row.get("state") in _STATES
                 and row.get("action") in OPERATIONS["gatt"]
                 and row.get("characteristic") in (None, *CHARACTERISTICS)
                 and (row.get("value") is None or _byte(row["value"])))
        result["events"].append({k: row[k] for k in ("seq", "state", "action", "characteristic", "value")
                                 if k in row})
    return result


def public_snapshot(channel, snapshot):
    _require(type(snapshot) is dict and channel in OPERATIONS)
    return _runtime(snapshot) if channel == "runtime" else _gatt(snapshot)
