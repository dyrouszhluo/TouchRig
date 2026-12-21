"""Bounded, read-only queries shared by iOS and Android RuntimeKit sessions."""

from .session_protocol import SESSION_ID, invalid

READS = ("status", "snapshot", "changes", "wait")
FIELDS = {
    "after": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1},
    "processInstance": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
    "timeoutMs": {"type": "integer", "minimum": 0, "maximum": 5000},
    "where": {"type": "object", "maxProperties": 1,
              "description": 'One equality match, e.g. {"login.status":"signed-in"} or {"storage.learned":3}.'},
}
DESCRIPTION = ("Read live Debug SDK state. For changes supply processInstance and after=last seq. "
               "For wait also supply where (one equality) and check matched, gap and freshness.")


def validate_query(args, *, android=False):
    from .runtime_contract import _safe

    operation = args.get("operation")
    allowed = READS + (("connect", "disconnect") if android else ())
    if operation not in allowed:
        raise invalid("operation")
    options = FIELDS.keys() & args.keys()
    if operation not in ("changes", "wait") and options:
        raise invalid("stream options")
    for key in options:
        value, rule = args[key], FIELDS[key]
        if rule["type"] == "integer":
            if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                raise invalid(key)
        elif key == "processInstance":
            if type(value) is not str or not SESSION_ID.fullmatch(value):
                raise invalid(key)
    if args.get("after", 0) and "processInstance" not in args:
        raise invalid("processInstance")
    if operation == "wait":
        if not {"where", "after", "processInstance"} <= options or "limit" in options:
            raise invalid("wait options")
        where = args["where"]
        if type(where) is not dict or len(where) != 1:
            raise invalid("where")
        from .runtime_stream import condition_path
        field, expected = next(iter(where.items()))
        condition_path(field)
        if not (type(expected) is bool or (type(expected) is int and abs(expected) < 2**53) or _safe(expected)):
            raise invalid("where")
    elif "where" in options:
        raise invalid("where")


def query(stream, args):
    validate_query(args)
    op = args["operation"]
    if op == "status":
        return stream.status()
    if op == "snapshot":
        return stream.snapshot()
    if op == "changes":
        return stream.changes(args.get("after", 0), args.get("limit", 20),
                              args.get("timeoutMs", 0), args.get("processInstance"))
    field, expected = next(iter(args["where"].items()))
    return stream.wait(field, expected, args["after"], args["processInstance"], args.get("timeoutMs", 5000))
