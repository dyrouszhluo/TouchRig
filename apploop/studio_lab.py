"""Bindings for the two disposable targets in a supervised Studio demo."""

from dataclasses import dataclass, field
import re
from threading import Event, Lock
import time

from .inventory import _key
from .session_protocol import SESSION_ID


@dataclass(frozen=True)
class MobileLab:
    session: str
    serial: str
    lease: str
    stop: Event
    deadline: float = field(default_factory=lambda: time.monotonic() + 900)
    edits: Lock = field(default_factory=Lock, repr=False, compare=False)

    def __post_init__(self):
        if not (SESSION_ID.fullmatch(self.session) and SESSION_ID.fullmatch(self.lease)
                and re.fullmatch(r"emulator-[0-9]{4}", self.serial)):
            raise ValueError("Invalid lab targets.")

    @property
    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    @property
    def key(self):
        return _key("android", self.lease)

    def layout(self):
        card = dict(x=0, y=0, depth=1, imported=True, manual=True, template=False, path="", scheme="")
        android = dict(card, model="android", key=self.key, name="Android Lab", link=None, demo=False,
                       y=12, depth=2)
        ipad = dict(card, model="ipad", key="demo-pad", name="Input Lab", link=self.session, demo=True,
                    x=273)
        return dict(version=1, configurations=[android, ipad], selected=self.key, hidden=[],
                    view=None, inspector=None, timeline=False)

    def devices(self, engine):
        # Only expose the bound AVD. Do not enumerate personal iOS devices.
        result = engine.call("apploop_android_devices", {})
        if not result.get("ok"):
            return result
        rows = [dict(row, key=self.key, model="android", name="Android Lab")
                for row in result["devices"] if row.get("kind") == "emulator"
                and row.get("serial") == self.serial and row.get("leaseId") == self.lease]
        return {"ok": True, "exitCode": 0, "devices": rows,
                "sources": {"android": {"available": True, "count": len(rows)}}}

    def check(self, engine, args):
        report = engine.call("apploop_journey_run", {
            "name": args["name"], "requestId": args["requestId"], "bundled": True,
            "ios": {"sessionId": self.session},
            "android": {"serial": self.serial, "leaseId": self.lease, "package": "dev.apploop.androidlab"},
        })
        # A completed report may include failed business assertions. Preserve
        # it for the inspector; transport/provider errors have no such report.
        if "targets" not in report:
            return report
        return {"ok": True, "exitCode": 0, "report": report}

    def allows(self, action, args):
        # Further schema, process and lease checks run inside each provider.
        if self.stop.is_set() or self.remaining <= 0:
            return False
        if action in ("lab_end", "list", "devices_list"):
            return args == {}
        if action == "lab_check":
            return (set(args) == {"name", "requestId"}
                    and args["name"] in ("runtime-login", "runtime-recovery")
                    and isinstance(args["requestId"], str)
                    and SESSION_ID.fullmatch(args["requestId"]) is not None)
        if action == "layout":
            return True
        if action in ("review_freeze", "review_gesture"):
            if "sessionId" in args:
                return args["sessionId"] == self.session and "serial" not in args
            return (args.get("serial") == self.serial and args.get("leaseId") == self.lease
                    and args.get("package", "dev.apploop.androidlab") == "dev.apploop.androidlab")
        if action in ("review_release", "review_create", "review_list", "review_show", "review_image",
                      "review_submit", "review_discard", "review_confirm", "review_reopen"):
            return True
        if action == "android_timeline":
            return (args.get("serial") == self.serial and args.get("leaseId") == self.lease
                    and args.get("package") == "dev.apploop.androidlab" and "allowDevice" not in args)
        if action == "android_stream":
            return args == {"serial": self.serial, "leaseId": self.lease, "operation": "snapshot",
                            "package": "dev.apploop.androidlab"}
        if action in ("android_snapshot", "android_preview", "android_tap"):
            return (args.get("serial") == self.serial and args.get("leaseId") == self.lease
                    and "allowDevice" not in args and (action != "android_tap"
                    or str(args.get("resourceId", "")).startswith("dev.apploop.androidlab:id/")))
        if args.get("sessionId") != self.session:
            return False
        if action == "source":
            return (args.get("camera") in ("off", "synthetic") and
                    args.get("microphone") in ("off", "synthetic") and not args.get("allowDevice"))
        return action in ("events", "status", "stream", "timeline", "pencil", "runtime", "gatt", "gallery", "tap", "snapshot", "preview")
