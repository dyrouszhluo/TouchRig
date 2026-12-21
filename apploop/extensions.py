"""Explicit provider registry. Projects cannot load Python modules or add tools."""
import argparse
import json
import math
import re

from . import (android, android_build, android_diagnostics, android_sdk, android_stream, conditions, delivery, inventory, journey,
               mac_runner, physical, physical_tests, pool, review, trace_tools)
from .extension_api import Fault
from .session_protocol import SessionError, private_directory

PROVIDERS = (android, android_build, android_diagnostics, android_sdk, android_stream, trace_tools, conditions, physical, physical_tests,
             inventory, journey, pool, delivery, mac_runner, review)
TOOLS = [entry for module in PROVIDERS for entry in module.TOOLS]
_BY_NAME = {entry["name"]: (module, entry["inputSchema"])
            for module in PROVIDERS for entry in module.TOOLS}
if len(_BY_NAME) != len(TOOLS):
    raise RuntimeError("Duplicate AppLoop extension registration")


def _check(value, rule, depth=0):
    """Small schema subset shared by all registered extensions."""
    if depth > 12:
        return False
    kind = rule.get("type")
    if "enum" in rule and value not in rule["enum"]:
        return False
    if kind == "string":
        return (type(value) is str and rule.get("minLength", 0) <= len(value) <= rule.get("maxLength", 4096)
                and all(c.isprintable() or rule.get("format") == "multiline" and c in "\n\r\t" for c in value)
                and ("pattern" not in rule or re.fullmatch(rule["pattern"], value) is not None))
    if kind == "boolean":
        return type(value) is bool
    if kind in ("integer", "number"):
        return ((type(value) is int or kind == "number" and type(value) is float and math.isfinite(value))
                and rule.get("minimum", -(2**53 - 1)) <= value <= rule.get("maximum", 2**53 - 1))
    if kind == "array":
        return (type(value) is list and rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", 1024)
                and all(_check(item, rule.get("items", {}), depth + 1) for item in value))
    if kind == "object":
        if (type(value) is not dict or len(value) > rule.get("maxProperties", 256)
                or not set(rule.get("required", ())) <= value.keys()):
            return False
        props, extra = rule.get("properties", {}), rule.get("additionalProperties", True)
        for key, item in value.items():
            spec = props.get(key, extra)
            if type(key) is not str or spec is False or (spec is not True and not _check(item, spec, depth + 1)):
                return False
        return True
    return False


def supports(name):
    return isinstance(name, str) and name in _BY_NAME


def _state(engine):
    if not engine.project.is_dir():
        raise Fault("PROJECT_NOT_FOUND", "Project directory does not exist.", 2)
    engine.root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return private_directory(engine.root, create=True)


def _invoke(function):
    try:
        payload = function()
        if type(payload) is not dict:
            raise ValueError("No response")
        json.dumps(payload, allow_nan=False)
        return {"ok": payload.get("exitCode", 0) == 0 and "error" not in payload, "exitCode": 0, **payload}
    except (Fault, SessionError) as exc:
        return {"ok": False, "exitCode": exc.exit_code, "error": {"code": exc.code, "message": str(exc)}}
    except Exception:
        return {"ok": False, "exitCode": 4,
                "error": {"code": "PROVIDER_ERROR", "message": "The provider could not finish the operation."}}


def call(engine, name, args, *, profile="all"):
    def dispatch():
        module, schema = _BY_NAME[name]
        if not _check(args, schema):
            raise Fault("INVALID_ARGUMENTS", "Arguments do not match the tool schema.", 2)
        options = {"profile": profile} if module is review else {}
        return module.handle(name.removeprefix("apploop_"), args, engine.project, _state(engine), **options)
    return _invoke(dispatch)


def approve(engine, args):
    # Deliberately absent from the registry, Studio and MCP.
    return _invoke(lambda: delivery.local_approve(engine.project, _state(engine), args.delivery_id,
                                                  args.stage, args.digest))


def add_parsers(subparsers):
    groups = {}
    for entry in TOOLS:
        name = entry["name"].removeprefix("apploop_")
        group, operation = name.split("_", 1)
        if group not in groups:
            parser = subparsers.add_parser(group, help=f"{group.capitalize()} operations", allow_abbrev=False)
            groups[group] = parser.add_subparsers(required=True)
        parser = groups[group].add_parser(operation.replace("_", "-"), help=entry["description"],
                                          description=entry["description"], allow_abbrev=False)
        schema = entry["inputSchema"]
        parser.set_defaults(extension=entry["name"])
        for key, spec in schema["properties"].items():
            flag = "--" + re.sub(r"([A-Z])", r"-\1", key).lower()
            options = {"dest": "opt_" + key, "required": key in schema["required"],
                       "help": spec.get("description", ""), "default": argparse.SUPPRESS}
            if "enum" in spec:
                options["choices"] = spec["enum"]
            kind = spec["type"]
            if kind == "boolean":
                options["action"] = argparse.BooleanOptionalAction
            elif kind in ("array", "object"):
                options.update(type=json.loads, metavar="JSON")
            elif kind in ("integer", "number"):
                options["type"] = int if kind == "integer" else float
            parser.add_argument(flag, **options)
    permission = groups["delivery"].add_parser("approve", help="Approve one exact digest locally in a terminal",
                                                allow_abbrev=False)
    permission.set_defaults(approval=True)
    permission.add_argument("--delivery-id", required=True)
    permission.add_argument("--stage", choices=delivery.STAGES, required=True)
    permission.add_argument("--digest", required=True)
