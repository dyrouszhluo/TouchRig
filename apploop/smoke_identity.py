"""Sample the app's registered test identity over a per-launch Debug SDK stream."""

from time import monotonic, sleep
from uuid import uuid4

from .app_exit import ProcessGone
from .core import Engine
from .extension_api import Fault
from .review_capture import _identity
from .runtime_contract import _safe
from .runtime_stream import RuntimeStream
from .session_protocol import SessionError

_SAMPLE_TIMEOUT = 0.5


def unknown():
    return {"status": "unknown"}


class SmokeIdentity:
    def __init__(self, project, bundle):
        self.project = project
        self.bundle = bundle
        self.stream = None

    def start(self):
        try:
            stream = RuntimeStream("ios", self.bundle)
            stream.__enter__()
        except SessionError:
            return {}
        self.stream = stream
        return {"APPLOOP_RUNTIME": "1", "APPLOOP_STREAM_PORT": str(stream.port),
                "APPLOOP_STREAM_KEY": stream.key}

    def bind(self, pid):
        if self.stream is not None:
            try:
                self.stream.bind_pid(pid)
            except SessionError:
                self.close()

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None

    def cursor(self):
        """Small, stable process and route marker bracketing an opted-in screenshot."""
        from .timeline import _symbol
        if self.stream is None:
            return None
        result = self.stream.snapshot()
        if (result.get("freshness") != "fresh" or result.get("connected") is not True
                or result.get("gap") is not False or not result.get("processInstance")):
            return None
        snapshot = result.get("snapshot") or {}
        route = snapshot.get("route")
        if not _symbol(route):
            return None
        return {"processInstance": result["processInstance"], "seq": result["seq"], "route": route}

    def sample(self, stopped):
        if self.stream is None:
            return unknown()
        try:
            deadline = monotonic() + _SAMPLE_TIMEOUT
            while not stopped():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                if self.stream.status()["freshness"] != "fresh":
                    sleep(min(0.025, remaining))
                    continue
                snapshot = self.stream.request(uuid4().hex, "inspect", {}, timeout=remaining)
                if stopped():
                    break
                login = snapshot["login"]
                if login["status"] == "signed-out" and login.get("alias") is None:
                    return {"status": "signed-out"}
                if login["status"] == "signed-in" and _safe(login.get("alias")):
                    proof = _identity(Engine(self.project).root, login["alias"])
                    if not stopped():
                        return {"status": "signed-in", "accountProof": proof}
                break
        except (Fault, OSError, ProcessGone, SessionError, ValueError):
            pass
        return unknown()
