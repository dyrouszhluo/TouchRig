"""Control v1 standalone in-memory engine, fake clock, and shared operation catalog."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

PROTOCOL_VERSION = "1.0"

EXIT_OK = 0
EXIT_ASSERT_FAILED = 1
EXIT_CONFIG_ERROR = 2
EXIT_CAPABILITY_MISSING = 3
EXIT_EXECUTION_ERROR = 4
EXIT_CANCELLED = 5


class ControlError(Exception):
    """Structured Control v1 error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_CONFIG_ERROR,
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.retryable = retryable
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "protocol": PROTOCOL_VERSION,
            "error": {
                "code": self.code,
                "message": self.message,
                "retryable": self.retryable,
                "details": self.details,
            },
        }


class FakeClock:
    """Deterministic fake clock in milliseconds."""

    def __init__(self, start_ms: int = 1_700_000_000_000) -> None:
        self._now_ms = start_ms

    def now_ms(self) -> int:
        return self._now_ms

    def advance(self, delta_ms: int) -> int:
        if delta_ms < 0:
            raise ValueError("delta_ms must be non-negative")
        self._now_ms += delta_ms
        return self._now_ms


CATALOG: List[Dict[str, Any]] = [
    {
        "operation": "describe",
        "cliCommand": "describe",
        "mcpName": "apploop_describe",
        "description": "Describe Control v1 protocol version, engine identity, and available operations.",
        "minProtocolVersion": "1.0",
        "permissions": ["read"],
        "sideEffect": "none",
        "timeoutMs": 5000,
        "cancellable": False,
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "outputSchema": {
            "type": "object",
            "required": ["protocol", "engineId", "projectId", "operations"],
        },
    },
    {
        "operation": "submit",
        "cliCommand": "submit",
        "mcpName": "apploop_submit",
        "description": "Submit a scenario run with idempotent requestId.",
        "minProtocolVersion": "1.0",
        "permissions": ["run:write"],
        "sideEffect": "write",
        "timeoutMs": 30000,
        "cancellable": True,
        "inputSchema": {
            "type": "object",
            "required": ["requestId", "scenario"],
            "properties": {
                "requestId": {"type": "string", "minLength": 1},
                "scenario": {"type": "string", "minLength": 1},
                "params": {"type": "object"},
                "wait": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "required": ["protocol", "requestId", "runId", "state", "deduplicated"],
        },
    },
    {
        "operation": "status",
        "cliCommand": "status",
        "mcpName": "apploop_run_status",
        "description": "Query run state, cleanup status, and incremental events by cursor.",
        "minProtocolVersion": "1.0",
        "permissions": ["read"],
        "sideEffect": "none",
        "timeoutMs": 5000,
        "cancellable": False,
        "inputSchema": {
            "type": "object",
            "required": ["runId"],
            "properties": {
                "runId": {"type": "string", "minLength": 1},
                "cursor": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "required": ["protocol", "runId", "state", "cleanup", "events", "nextCursor"],
        },
    },
    {
        "operation": "cancel",
        "cliCommand": "cancel",
        "mcpName": "apploop_run_cancel",
        "description": "Cancel an active run and finalize cleanup while keeping status/report queryable.",
        "minProtocolVersion": "1.0",
        "permissions": ["run:write"],
        "sideEffect": "write",
        "timeoutMs": 10000,
        "cancellable": False,
        "inputSchema": {
            "type": "object",
            "required": ["runId"],
            "properties": {
                "runId": {"type": "string", "minLength": 1},
                "reason": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "required": ["protocol", "runId", "state", "cleanup"],
        },
    },
    {
        "operation": "report",
        "cliCommand": "report",
        "mcpName": "apploop_run_report",
        "description": "Read structured Report v1 summary for a run, including cancelled runs.",
        "minProtocolVersion": "1.0",
        "permissions": ["read"],
        "sideEffect": "none",
        "timeoutMs": 5000,
        "cancellable": False,
        "inputSchema": {
            "type": "object",
            "required": ["runId"],
            "properties": {"runId": {"type": "string", "minLength": 1}},
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "required": ["protocol", "runId", "outcome", "cleanup", "inputs", "evidence", "unverified"],
        },
    },
    {
        "operation": "artifact",
        "cliCommand": "artifact",
        "mcpName": "apploop_artifact_read",
        "description": "Read a redacted artifact slice by runId, artifactId, offset, and limit.",
        "minProtocolVersion": "1.0",
        "permissions": ["read"],
        "sideEffect": "none",
        "timeoutMs": 5000,
        "cancellable": False,
        "inputSchema": {
            "type": "object",
            "required": ["runId", "artifactId"],
            "properties": {
                "runId": {"type": "string", "minLength": 1},
                "artifactId": {"type": "string", "minLength": 1},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 65536},
            },
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "required": ["protocol", "runId", "artifactId", "offset", "totalBytes", "eof", "data"],
        },
    },
]

SCENARIOS: Dict[str, Dict[str, Any]] = {
    "scan-login-pass": {
        "mode": "pass",
        "inputs": {"camera": {"source": "fixture", "delivered": "videoDataOutput"}},
        "unverified": ["physical_camera", "system_permission_prompt"],
    },
    "scan-login-fail": {
        "mode": "fail",
        "inputs": {"camera": {"source": "fixture", "delivered": "videoDataOutput"}},
        "failure": {
            "code": "ASSERT_TIMEOUT",
            "step": 5,
            "expected": "retryButton visible",
        },
        "unverified": ["physical_camera", "system_permission_prompt"],
    },
    "scan-login-slow": {
        "mode": "slow",
        "inputs": {"camera": {"source": "fixture", "delivered": "videoDataOutput"}},
        "unverified": ["physical_camera", "system_permission_prompt"],
    },
}


def _canonical_fingerprint(project_id: str, scenario: str, params: Dict[str, Any]) -> str:
    payload = json.dumps(
        {"projectId": project_id, "scenario": scenario, "params": params},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class RunRecord:
    run_id: str
    request_id: str
    scenario: str
    params: Dict[str, Any]
    state: str
    cleanup: str
    created_at_ms: int
    updated_at_ms: int
    inputs: Dict[str, Any]
    unverified: List[str]
    failure: Optional[Dict[str, Any]] = None
    cancel_reason: Optional[str] = None
    events: List[Dict[str, Any]] = field(default_factory=list)
    artifacts: Dict[str, str] = field(default_factory=dict)


class InMemoryControlEngine:
    """In-memory Control v1 engine shared directly by CLI and MCP."""

    def __init__(
        self,
        *,
        engine_id: str = "control-v1-mem",
        project_id: str = "demo-project",
        clock: Optional[FakeClock] = None,
    ) -> None:
        self.engine_id = engine_id
        self.project_id = project_id
        self.clock = clock or FakeClock()
        self._seq = 0
        self.execution_count = 0
        self._runs: Dict[str, RunRecord] = {}
        self._requests: Dict[Tuple[str, str], Tuple[str, str]] = {}

    def describe(self) -> Dict[str, Any]:
        return {
            "protocol": PROTOCOL_VERSION,
            "engineId": self.engine_id,
            "projectId": self.project_id,
            "scenarios": sorted(SCENARIOS.keys()),
            "operations": CATALOG,
        }

    def submit(
        self,
        *,
        request_id: str,
        scenario: str,
        params: Optional[Dict[str, Any]] = None,
        wait: bool = False,
    ) -> Dict[str, Any]:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ControlError(
                "INVALID_REQUEST_ID",
                "requestId must be a non-empty string",
                exit_code=EXIT_CONFIG_ERROR,
            )
        if scenario not in SCENARIOS:
            raise ControlError(
                "UNKNOWN_SCENARIO",
                f"Unknown scenario: {scenario}",
                exit_code=EXIT_CONFIG_ERROR,
                details={"scenario": scenario, "available": sorted(SCENARIOS.keys())},
            )
        norm_params = params if params is not None else {}
        if not isinstance(norm_params, dict):
            raise ControlError(
                "INVALID_PARAMS",
                "params must be an object",
                exit_code=EXIT_CONFIG_ERROR,
            )

        key = (self.project_id, request_id)
        fp = _canonical_fingerprint(self.project_id, scenario, norm_params)
        if key in self._requests:
            existing_fp, existing_run_id = self._requests[key]
            if existing_fp != fp:
                raise ControlError(
                    "REQUEST_ID_CONFLICT",
                    f"requestId '{request_id}' already used with different parameters",
                    exit_code=EXIT_CONFIG_ERROR,
                    details={"requestId": request_id, "existingRunId": existing_run_id},
                )
            rec = self._runs[existing_run_id]
            return {
                "protocol": PROTOCOL_VERSION,
                "requestId": request_id,
                "runId": rec.run_id,
                "state": rec.state,
                "deduplicated": True,
            }

        self._seq += 1
        self.execution_count += 1
        run_id = f"r{self._seq}"
        spec = SCENARIOS[scenario]
        now = self.clock.now_ms()

        rec = RunRecord(
            run_id=run_id,
            request_id=request_id,
            scenario=scenario,
            params=norm_params,
            state="running",
            cleanup="pending",
            created_at_ms=now,
            updated_at_ms=now,
            inputs=spec["inputs"],
            unverified=list(spec["unverified"]),
            events=[
                {"seq": 1, "tsMs": now, "type": "run.started", "scenario": scenario},
            ],
            artifacts={
                "frame-stats": json.dumps(
                    {"delivered": "videoDataOutput", "frames": 12, "token": "[REDACTED]"},
                    sort_keys=True,
                ),
                "http-login": json.dumps(
                    {"method": "POST", "path": "/login", "status": 500, "auth": "[REDACTED]"},
                    sort_keys=True,
                ),
            },
        )

        mode = spec["mode"]
        if mode == "pass" or (mode == "slow" and wait):
            done_ts = self.clock.advance(250)
            rec.state = "succeeded"
            rec.cleanup = "complete"
            rec.updated_at_ms = done_ts
            rec.events.append({"seq": 2, "tsMs": done_ts, "type": "run.completed", "outcome": "passed"})
        elif mode == "fail":
            fail_ts = self.clock.advance(300)
            rec.state = "failed"
            rec.cleanup = "complete"
            rec.updated_at_ms = fail_ts
            rec.failure = dict(spec["failure"])
            rec.events.append(
                {
                    "seq": 2,
                    "tsMs": fail_ts,
                    "type": "run.failed",
                    "code": rec.failure["code"],
                }
            )
        else:
            # slow + async (wait=False): stays running so caller can poll or cancel
            tick_ts = self.clock.advance(50)
            rec.updated_at_ms = tick_ts
            rec.events.append({"seq": 2, "tsMs": tick_ts, "type": "camera.consumerReady"})

        self._runs[run_id] = rec
        self._requests[key] = (fp, run_id)
        return {
            "protocol": PROTOCOL_VERSION,
            "requestId": request_id,
            "runId": run_id,
            "state": rec.state,
            "deduplicated": False,
        }

    def _get_run(self, run_id: str) -> RunRecord:
        if run_id not in self._runs:
            raise ControlError(
                "RUN_NOT_FOUND",
                f"Run '{run_id}' not found",
                exit_code=EXIT_CONFIG_ERROR,
                details={"runId": run_id},
            )
        return self._runs[run_id]

    def status(self, *, run_id: str, cursor: int = 0) -> Dict[str, Any]:
        if not isinstance(cursor, int) or cursor < 0:
            raise ControlError("INVALID_CURSOR", "cursor must be a non-negative integer")
        rec = self._get_run(run_id)
        sliced = rec.events[cursor:]
        res: Dict[str, Any] = {
            "protocol": PROTOCOL_VERSION,
            "runId": rec.run_id,
            "requestId": rec.request_id,
            "scenario": rec.scenario,
            "state": rec.state,
            "cleanup": rec.cleanup,
            "updatedAtMs": rec.updated_at_ms,
            "events": sliced,
            "nextCursor": len(rec.events),
        }
        if rec.failure is not None:
            res["failure"] = rec.failure
        if rec.cancel_reason is not None:
            res["cancelReason"] = rec.cancel_reason
        return res

    def cancel(self, *, run_id: str, reason: Optional[str] = None) -> Dict[str, Any]:
        rec = self._get_run(run_id)
        if rec.state == "running":
            ts = self.clock.advance(100)
            rec.state = "cancelled"
            rec.cleanup = "complete"
            rec.updated_at_ms = ts
            rec.cancel_reason = reason or "user_requested"
            rec.events.append(
                {
                    "seq": len(rec.events) + 1,
                    "tsMs": ts,
                    "type": "run.cancelled",
                    "reason": rec.cancel_reason,
                }
            )
        return {
            "protocol": PROTOCOL_VERSION,
            "runId": rec.run_id,
            "state": rec.state,
            "cleanup": rec.cleanup,
            "cancelReason": rec.cancel_reason,
        }

    def report(self, *, run_id: str) -> Dict[str, Any]:
        rec = self._get_run(run_id)
        outcome_map = {
            "succeeded": "passed",
            "failed": "failed",
            "cancelled": "cancelled",
            "running": "running",
        }
        res: Dict[str, Any] = {
            "protocol": PROTOCOL_VERSION,
            "runId": rec.run_id,
            "scenario": rec.scenario,
            "outcome": outcome_map[rec.state],
            "cleanup": rec.cleanup,
            "inputs": rec.inputs,
            "evidence": sorted(rec.artifacts.keys()),
            "unverified": rec.unverified,
        }
        if rec.failure is not None:
            res["failure"] = rec.failure
        if rec.cancel_reason is not None:
            res["cancelReason"] = rec.cancel_reason
        return res

    def artifact(
        self,
        *,
        run_id: str,
        artifact_id: str,
        offset: int = 0,
        limit: int = 1024,
    ) -> Dict[str, Any]:
        if not isinstance(offset, int) or offset < 0:
            raise ControlError("INVALID_OFFSET", "offset must be a non-negative integer")
        if not isinstance(limit, int) or limit < 1 or limit > 65536:
            raise ControlError("INVALID_LIMIT", "limit must be between 1 and 65536")
        rec = self._get_run(run_id)
        if artifact_id not in rec.artifacts:
            raise ControlError(
                "ARTIFACT_NOT_FOUND",
                f"Artifact '{artifact_id}' not found for run '{run_id}'",
                exit_code=EXIT_CONFIG_ERROR,
                details={"runId": run_id, "artifactId": artifact_id},
            )
        raw = rec.artifacts[artifact_id].encode("utf-8")
        chunk = raw[offset : offset + limit]
        return {
            "protocol": PROTOCOL_VERSION,
            "runId": rec.run_id,
            "artifactId": artifact_id,
            "offset": offset,
            "totalBytes": len(raw),
            "eof": offset + len(chunk) >= len(raw),
            "data": chunk.decode("utf-8", errors="replace"),
        }

    def export_state(self) -> Dict[str, Any]:
        return {
            "engineId": self.engine_id,
            "projectId": self.project_id,
            "nowMs": self.clock.now_ms(),
            "seq": self._seq,
            "executionCount": self.execution_count,
            "requests": [
                {"projectId": k[0], "requestId": k[1], "fingerprint": v[0], "runId": v[1]}
                for k, v in self._requests.items()
            ],
            "runs": {
                rid: {
                    "run_id": r.run_id,
                    "request_id": r.request_id,
                    "scenario": r.scenario,
                    "params": r.params,
                    "state": r.state,
                    "cleanup": r.cleanup,
                    "created_at_ms": r.created_at_ms,
                    "updated_at_ms": r.updated_at_ms,
                    "inputs": r.inputs,
                    "unverified": r.unverified,
                    "failure": r.failure,
                    "cancel_reason": r.cancel_reason,
                    "events": r.events,
                    "artifacts": r.artifacts,
                }
                for rid, r in self._runs.items()
            },
        }

    @classmethod
    def from_state(cls, data: Dict[str, Any]) -> "InMemoryControlEngine":
        eng = cls(
            engine_id=data["engineId"],
            project_id=data["projectId"],
            clock=FakeClock(start_ms=data["nowMs"]),
        )
        eng._seq = data["seq"]
        eng.execution_count = data["executionCount"]
        for item in data["requests"]:
            eng._requests[(item["projectId"], item["requestId"])] = (
                item["fingerprint"],
                item["runId"],
            )
        for rid, r in data["runs"].items():
            eng._runs[rid] = RunRecord(**r)
        return eng


def exit_code_for_state(state: str, *, wait: bool) -> int:
    if not wait:
        return EXIT_OK
    if state == "succeeded":
        return EXIT_OK
    if state == "failed":
        return EXIT_ASSERT_FAILED
    if state == "cancelled":
        return EXIT_CANCELLED
    return EXIT_EXECUTION_ERROR
