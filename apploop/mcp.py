"""MCP (Model Context Protocol) JSON-RPC 2.0 stdio server for AppLoop."""

from __future__ import annotations

import json
import re
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from . import __version__
from .review import STATES

JSONRPC_VERSION = "2.0"
SUPPORTED_PROTOCOL_VERSIONS: Tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
SERVER_INFO: Dict[str, str] = {
    "name": "apploop",
    "version": __version__,
}

_IMAGE_TOOLS = {
    "apploop_android_preview": "image/png",
    "apploop_devices_preview": "image/png",
    "apploop_session_preview": "image/jpeg",
}

_REVIEW_LIST = "apploop_review_list"
_REVIEW_SHOW = "apploop_review_show"
_REVIEW_URI = "touchrig://review/"
_REVIEW_ID = re.compile(r"[a-f0-9]{32}")
_REVIEW_PHASES = tuple(state for state in STATES if state != "draft")
_REVIEW_PAGE_SIZE = 50
_REVIEW_CURSOR = re.compile(r"review:([1-9][0-9]{0,15})")
_JSON_MIME = "application/json"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SERVER_NOT_INITIALIZED = -32002
RESOURCE_NOT_FOUND = -32002


def _jsonrpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any, code: int, message: str, data: Any = None
) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": err}


def _load_catalog_tools() -> List[Dict[str, Any]]:
    try:
        from apploop import catalog  # type: ignore

        tools = getattr(catalog, "TOOLS", None)
        if isinstance(tools, list):
            return list(tools)
    except Exception:
        pass
    return []


class MCPServer:
    """Stateful MCP JSON-RPC 2.0 server backed by an AppLoop engine."""

    def __init__(
        self,
        engine: Any,
        tools: Optional[Iterable[Dict[str, Any]]] = None,
    ) -> None:
        self._engine = engine
        self._explicit_tools = list(tools) if tools is not None else None
        self.initialized = False
        self.client_initialized = False
        self.protocol_version: Optional[str] = None
        self._review_resources = False

    def _get_tools(self, *, fallback: bool = True) -> List[Dict[str, Any]]:
        if self._explicit_tools is not None:
            return list(self._explicit_tools)
        try:
            described = self._engine.call("apploop_describe", {})
            if isinstance(described, dict) and isinstance(described.get("tools"), list):
                return list(described["tools"])
        except Exception:
            pass
        return _load_catalog_tools() if fallback else []

    def _negotiate_version(self, requested: Any) -> str:
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            return requested
        return SUPPORTED_PROTOCOL_VERSIONS[0]

    def _handle_initialize(self, req_id: Any, params: Any) -> Dict[str, Any]:
        if params is not None and not isinstance(params, dict):
            return _jsonrpc_error(req_id, INVALID_PARAMS, "params must be an object")
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        negotiated = self._negotiate_version(requested)
        self.initialized = True
        self.protocol_version = negotiated
        tool_names = {
            tool["name"] for tool in self._get_tools(fallback=False)
            if isinstance(tool, dict) and isinstance(tool.get("name"), str)
        }
        self._review_resources = {_REVIEW_LIST, _REVIEW_SHOW} <= tool_names
        capabilities = {"tools": {"listChanged": False}}
        if self._review_resources:
            capabilities["resources"] = {"subscribe": False, "listChanged": False}
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": negotiated,
                "capabilities": capabilities,
                "serverInfo": dict(SERVER_INFO),
            },
        )

    def _handle_tools_list(self, req_id: Any, params: Any) -> Dict[str, Any]:
        if params is not None and not isinstance(params, dict):
            return _jsonrpc_error(req_id, INVALID_PARAMS, "params must be an object")
        return _jsonrpc_result(req_id, {"tools": self._get_tools()})

    def _handle_tools_call(self, req_id: Any, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, INVALID_PARAMS, "params must be an object")
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _jsonrpc_error(req_id, INVALID_PARAMS, "tool name must be a non-empty string")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, INVALID_PARAMS, "arguments must be an object")

        try:
            payload = self._engine.call(name, arguments)
        except Exception as exc:
            payload = {
                "error": {
                    "code": "internal_error",
                    "message": str(exc) or exc.__class__.__name__,
                },
                "exitCode": 4,
            }

        if not isinstance(payload, dict):
            payload = {"result": payload}

        is_error = bool(payload.get("error")) or payload.get("ok") is False
        image = None
        mime_type = _IMAGE_TOOLS.get(name)
        if name in ("apploop_review_image", "apploop_review_freeze") and not is_error:
            payload = dict(payload)
            source = payload
            if "frame" in payload:
                source = payload["frame"] = dict(payload["frame"])
            mime = source.get("mimeType")
            data = source.pop("data", None)
            if mime in ("image/png", "image/jpeg") and isinstance(data, str) and data:
                image = {"type": "image", "mimeType": mime, "data": data}
        elif mime_type:
            payload = dict(payload)
            data = payload.pop("data", None)
            if not is_error and payload.get("mimeType") == mime_type and isinstance(data, str) and data:
                image = {"type": "image", "mimeType": mime_type, "data": data}

        content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
        if image is not None:
            content.append(image)
        return _jsonrpc_result(req_id, {
            "content": content,
            "structuredContent": payload,
            "isError": is_error,
        })

    def _review_query(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        try:
            result = self._engine.call(name, arguments)
        except Exception:
            return {}
        return result if isinstance(result, dict) else {}

    def _handle_resources_list(self, req_id: Any, params: Any) -> Dict[str, Any]:
        if params is not None and not isinstance(params, dict):
            return _jsonrpc_error(req_id, INVALID_PARAMS, "params must be an object")
        arguments = {"limit": _REVIEW_PAGE_SIZE}
        if params and "cursor" in params:
            cursor = params["cursor"]
            match = _REVIEW_CURSOR.fullmatch(cursor) if isinstance(cursor, str) else None
            if match is None or int(match[1]) > (1 << 53) - 1:
                return _jsonrpc_error(req_id, INVALID_PARAMS, "Invalid resource cursor")
            arguments["before"] = int(match[1])

        payload = self._review_query(_REVIEW_LIST, arguments)
        cards = payload.get("cards")
        if payload.get("error") or payload.get("ok") is False or not isinstance(cards, list):
            return _jsonrpc_error(req_id, INTERNAL_ERROR, "Review resources are unavailable")
        resources = []
        for card in cards:
            # Only publish protocol-validated fields. Review summaries also contain author text.
            if not isinstance(card, dict):
                return _jsonrpc_error(req_id, INTERNAL_ERROR, "Review resources are unavailable")
            card_id, number, phase = card.get("cardId"), card.get("number"), card.get("state")
            if (not isinstance(card_id, str) or not _REVIEW_ID.fullmatch(card_id)
                    or type(number) is not int or not 0 < number <= (1 << 53) - 1
                    or phase not in _REVIEW_PHASES):
                return _jsonrpc_error(req_id, INTERNAL_ERROR, "Review resources are unavailable")
            resources.append({
                "uri": _REVIEW_URI + card_id,
                "name": f"Review card #{number}",
                "description": f"Review phase: {phase}",
                "mimeType": _JSON_MIME,
            })
        result: Dict[str, Any] = {"resources": resources}
        if resources and payload.get("hasMore"):
            result["nextCursor"] = f"review:{number}"
        return _jsonrpc_result(req_id, result)

    def _handle_resources_read(self, req_id: Any, params: Any) -> Dict[str, Any]:
        uri = params.get("uri") if isinstance(params, dict) else None
        if not isinstance(uri, str) or not uri.startswith(_REVIEW_URI):
            return _jsonrpc_error(req_id, INVALID_PARAMS, "Invalid review resource URI")
        card_id = uri[len(_REVIEW_URI):]
        if not _REVIEW_ID.fullmatch(card_id):
            return _jsonrpc_error(req_id, INVALID_PARAMS, "Invalid review resource URI")

        payload = self._review_query(_REVIEW_SHOW, {"cardId": card_id})
        error = payload.get("error")
        card = payload.get("card")
        if (isinstance(error, dict) and error.get("code") == "REVIEW_NOT_FOUND"
                or isinstance(card, dict) and card.get("state") == "draft"):
            return _jsonrpc_error(req_id, RESOURCE_NOT_FOUND, "Review resource not found")
        if (error or payload.get("ok") is False or not isinstance(card, dict)
                or card.get("cardId") != card_id or card.get("state") not in _REVIEW_PHASES):
            return _jsonrpc_error(req_id, INTERNAL_ERROR, "Review resource is unavailable")
        return _jsonrpc_result(req_id, {"contents": [{
            "uri": uri,
            "mimeType": _JSON_MIME,
            "text": json.dumps({"card": card}, ensure_ascii=True),
        }]})

    def _handle_single(self, msg: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict):
            return _jsonrpc_error(None, INVALID_REQUEST, "Request must be a JSON object")

        has_id = "id" in msg
        req_id = msg.get("id")
        if msg.get("jsonrpc") != JSONRPC_VERSION:
            return _jsonrpc_error(
                req_id if has_id else None,
                INVALID_REQUEST,
                "jsonrpc must be '2.0'",
            )

        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(
                req_id if has_id else None,
                INVALID_REQUEST,
                "method must be a non-empty string",
            )

        params = msg.get("params")

        # Notifications have no "id" member and MUST NOT receive a response.
        if not has_id:
            if method == "notifications/initialized":
                self.client_initialized = True
            return None

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "initialize":
            return self._handle_initialize(req_id, params)

        if not self.initialized:
            return _jsonrpc_error(
                req_id,
                SERVER_NOT_INITIALIZED,
                "Server not initialized",
            )

        if method == "tools/list":
            return self._handle_tools_list(req_id, params)

        if method == "tools/call":
            return self._handle_tools_call(req_id, params)

        if self._review_resources:
            if method == "resources/list":
                return self._handle_resources_list(req_id, params)
            if method == "resources/read":
                return self._handle_resources_read(req_id, params)
            if method == "resources/templates/list":
                if params is not None and not isinstance(params, dict):
                    return _jsonrpc_error(req_id, INVALID_PARAMS, "params must be an object")
                if params and "cursor" in params:
                    return _jsonrpc_error(req_id, INVALID_PARAMS, "Invalid resource cursor")
                return _jsonrpc_result(req_id, {"resourceTemplates": []})

        return _jsonrpc_error(req_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def handle_message(
        self, msg: Any
    ) -> Optional[Union[Dict[str, Any], List[Dict[str, Any]]]]:
        if isinstance(msg, list):
            if not msg:
                return _jsonrpc_error(None, INVALID_REQUEST, "Empty batch request")
            responses: List[Dict[str, Any]] = []
            for item in msg:
                resp = self._handle_single(item)
                if resp is not None:
                    responses.append(resp)
            return responses if responses else None
        return self._handle_single(msg)

    def handle_line(self, line: str) -> Optional[str]:
        stripped = line.strip()
        if not stripped:
            return None
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError as exc:
            resp: Any = _jsonrpc_error(None, PARSE_ERROR, f"Parse error: {exc.msg}")
        else:
            resp = self.handle_message(msg)
        if resp is None:
            return None
        return json.dumps(resp, separators=(",", ":"), ensure_ascii=False)

    def serve(self, stdin: Any = None, stdout: Any = None) -> None:
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer

        while True:
            raw = in_stream.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
            reply = self.handle_line(line)
            if reply is None:
                continue
            out_line = reply + "\n"
            try:
                out_stream.write(out_line.encode("utf-8"))
            except TypeError:
                out_stream.write(out_line)
            out_stream.flush()


def serve(engine: Any, stdin: Any = None, stdout: Any = None) -> None:
    """Run blocking MCP JSON-RPC 2.0 stdio server for the given AppLoop engine."""
    MCPServer(engine).serve(stdin=stdin, stdout=stdout)
