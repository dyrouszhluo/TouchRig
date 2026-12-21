"""Tool visibility for CLI descriptions and MCP servers."""

from typing import Any, Dict

PROFILES = ("all", "core", "ios", "android", "runner", "delivery")

_CORE = frozenset("apploop_" + name for name in (
    "doctor", "describe", "project_state", "build", "scenario_list", "scenario_run", "run_status",
    "run_report", "run_cancel", "artifact_read",
))
_DISCOVERY = frozenset(("apploop_doctor", "apploop_describe", "apploop_project_state"))


def visible(profile: str, name: str) -> bool:
    if profile == "all":
        return True
    if profile in ("core", "ios", "android") and name.startswith("apploop_review_"):
        return profile != "core" or name in {"apploop_review_list", "apploop_review_show", "apploop_review_image",
                                             "apploop_review_wait"}
    if profile == "core":
        return name in _CORE
    if profile == "ios":
        return (name in _CORE or name.startswith(("apploop_session_", "apploop_physical_", "apploop_journey_"))
                or name in ("apploop_conditions_scan", "apploop_devices_list", "apploop_devices_preview"))
    if profile == "android":
        return (name in _DISCOVERY or name.startswith(("apploop_android_", "apploop_journey_"))
                or name == "apploop_devices_list")
    if profile == "runner":
        return name in _DISCOVERY or name.startswith(("apploop_runner_", "apploop_pool_"))
    if profile == "delivery":
        return name in _DISCOVERY or name.startswith("apploop_delivery_")
    raise ValueError("Unknown tool profile")


class ProfileEngine:
    def __init__(self, engine: Any, profile: str):
        if profile not in PROFILES:
            raise ValueError("Unknown tool profile")
        self.engine = engine
        self.profile = profile

    def call(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if not visible(self.profile, name):
            return {"error": {"code": "unknown_tool", "message": "Tool is unavailable in this profile."}, "exitCode": 2}
        if name == "apploop_project_state" or name.startswith("apploop_review_"):
            # Only the host can set the visibility scope. The public schema has no profile parameter.
            return self.engine.call(name, arguments, profile=self.profile)
        result = self.engine.call(name, arguments)
        if name == "apploop_describe" and isinstance(result.get("tools"), list):
            return dict(result, tools=[tool for tool in result["tools"] if visible(self.profile, tool["name"])])
        return result
