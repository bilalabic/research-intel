"""Stateless MCP 2026-07-28 JSON-RPC 2.0 protocol dispatcher (ADR-006).

Implements:
- Stateless ``_meta`` (``protocolVersion``, ``clientCapabilities``) handling on every request
  with zero mandatory stateful handshake.
- Mandatory ``server/discover`` RPC (``protocolVersion``, ``serverInfo``, ``ttlMs``,
  ``cacheScope``, ``capabilities``, ``tools``, ``resources``).
- ``tools/list``, ``tools/call``, ``resources/list``, ``resources/read`` (MCP Apps ``ui://``),
  and ``elicitation/create`` structured Form-mode confirmation payload helper.
- Explicit rejection (JSON-RPC ``-32601``) of deprecated MCP ``2026-07-28`` primitives:
  ``roots/list``, ``sampling/createMessage``, ``logging/setLevel``.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from research_intel import __version__
from research_intel.core.security import redact_secrets
from research_intel.discovery.http_client import AcademicHttpClient
from research_intel.mcp.tools import (
    TOOL_NAMES,
    WorkspaceBoundaryError,
    execute_tool,
    get_tool_definitions,
    validate_workspace_path,
)
from research_intel.verify.retraction import RetractionWatchIndex

MCP_PROTOCOL_VERSION = "2026-07-28"
DEFAULT_DISCOVER_TTL_MS = 300_000
DEFAULT_CACHE_SCOPE = "workspace"

DEFAULT_UI_RESOURCE_URI = "ui://research-intel/evidence-explorer"
DEFAULT_UI_RESOURCE_MIME = "text/html;profile=mcp-app"

JSONRPC_VERSION = "2.0"
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

DEPRECATED_METHODS: dict[str, str] = {
    "roots/list": (
        "Method 'roots/list' is deprecated in MCP 2026-07-28 (ADR-006); workspace "
        "boundaries are enforced server-side via allowed_workspace_root."
    ),
    "sampling/createMessage": (
        "Method 'sampling/createMessage' is deprecated in MCP 2026-07-28 (ADR-006); "
        "the Layer 1 research-intel kernel performs zero LLM calls."
    ),
    "logging/setLevel": (
        "Method 'logging/setLevel' is deprecated in MCP 2026-07-28 (ADR-006); "
        "protocol-level logging mutation is unsupported."
    ),
}

_FORM_PRIMITIVE_TYPES: frozenset[str] = frozenset({"string", "number", "integer", "boolean"})


def jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success response dictionary."""
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": req_id,
        "result": result,
    }


def jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response dictionary with secret redaction."""
    err_obj: dict[str, Any] = {
        "code": int(code),
        "message": redact_secrets(message),
    }
    if data is not None:
        err_obj["data"] = data
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": req_id,
        "error": err_obj,
    }


def build_form_elicitation(
    message: str,
    fields: dict[str, dict[str, Any]],
    *,
    required: list[str] | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Build an MCP 2026-07-28 structured Form-mode elicitation payload.

    Enforces flat primitive field schemas (``string``, ``number``, ``integer``, ``boolean``)
    per the MCP Form-mode elicitation specification.
    """
    cleaned_msg = message.strip()
    if not cleaned_msg:
        raise ValueError("Elicitation message must not be empty.")
    if not isinstance(fields, dict) or not fields:
        raise ValueError("Form elicitation requires a non-empty fields dictionary.")

    validated_props: dict[str, dict[str, Any]] = {}
    for field_name, spec in fields.items():
        if not isinstance(field_name, str) or not field_name.strip():
            raise ValueError("Form field names must be non-empty strings.")
        if not isinstance(spec, dict):
            raise ValueError(f"Field schema for {field_name!r} must be a JSON object.")
        ftype = spec.get("type")
        if ftype not in _FORM_PRIMITIVE_TYPES:
            raise ValueError(
                f"Form elicitation field {field_name!r} has unsupported type {ftype!r}; "
                f"expected one of {sorted(_FORM_PRIMITIVE_TYPES)}."
            )
        validated_props[field_name] = dict(spec)

    req_fields = list(required) if required is not None else list(validated_props.keys())
    unknown_req = [f for f in req_fields if f not in validated_props]
    if unknown_req:
        raise ValueError(f"Required elicitation fields not defined in properties: {unknown_req}")

    schema: dict[str, Any] = {
        "type": "object",
        "properties": validated_props,
        "required": req_fields,
        "additionalProperties": False,
    }
    if title:
        schema["title"] = title

    return {
        "mode": "form",
        "message": cleaned_msg,
        "requestedSchema": schema,
    }


def build_confirmation_elicitation(
    action: str,
    message: str,
    *,
    require_rationale: bool = False,
) -> dict[str, Any]:
    """Build a structured Form-mode confirmation elicitation for sensitive operations."""
    fields: dict[str, dict[str, Any]] = {
        "confirmed": {
            "type": "boolean",
            "title": f"Confirm {action}",
            "description": "Explicit human approval required before proceeding.",
            "default": False,
        },
        "rationale": {
            "type": "string",
            "title": "Rationale",
            "description": "Optional brief justification recorded in scrubbed provenance.",
            "maxLength": 240,
        },
    }
    required = ["confirmed", "rationale"] if require_rationale else ["confirmed"]
    return build_form_elicitation(
        message,
        fields,
        required=required,
        title=f"Confirm Action: {action}",
    )


def _load_ui_resources_lazy() -> list[dict[str, Any]]:
    """Lazy-import MCP Apps UI resource descriptors from ``apps_ui`` if present."""
    try:
        from research_intel.mcp.apps_ui import list_ui_resources
    except ModuleNotFoundError as exc:
        if exc.name == "research_intel.mcp.apps_ui":
            return [
                {
                    "uri": DEFAULT_UI_RESOURCE_URI,
                    "name": "Research Intelligence Evidence Explorer",
                    "description": (
                        "Offline interactive Evidence Explorer displaying CG1-CG5 gates, "
                        "tiered sources, claims, and scrubbed provenance."
                    ),
                    "mimeType": DEFAULT_UI_RESOURCE_MIME,
                }
            ]
        raise
    return list(list_ui_resources())


def _resolve_ui_resource_uri() -> str:
    try:
        from research_intel.mcp.apps_ui import UI_RESOURCE_URI
    except ModuleNotFoundError as exc:
        if exc.name == "research_intel.mcp.apps_ui":
            return DEFAULT_UI_RESOURCE_URI
        raise
    return str(UI_RESOURCE_URI)


def _render_ui_resource_html_lazy(workspace_root: Path) -> str:
    """Lazy-import ``apps_ui.render_evidence_explorer_html`` with safe offline fallback."""
    try:
        from research_intel.mcp.apps_ui import render_evidence_explorer_html
    except ModuleNotFoundError as exc:
        if exc.name == "research_intel.mcp.apps_ui":
            safe_name = html.escape(workspace_root.name, quote=True)
            return (
                "<!doctype html>\n"
                '<html lang="en">\n'
                "<head><meta charset=\"utf-8\">"
                "<title>Research Intelligence Evidence Explorer</title></head>\n"
                f"<body><h1>Evidence Explorer</h1><p>Workspace: {safe_name}</p></body>\n"
                "</html>\n"
            )
        raise
    return str(render_evidence_explorer_html(workspace_root))


def _extract_request_meta(
    request: dict[str, Any],
    params: dict[str, Any],
) -> dict[str, Any]:
    """Extract stateless ``_meta`` envelope from top-level and ``params._meta``."""
    merged: dict[str, Any] = {}
    top_meta = request.get("_meta")
    if isinstance(top_meta, dict):
        merged.update(top_meta)
    param_meta = params.get("_meta")
    if isinstance(param_meta, dict):
        merged.update(param_meta)
    return merged


def _build_response_meta(request_meta: dict[str, Any]) -> dict[str, Any]:
    """Propagate safe stateless ``_meta`` metadata onto every MCP response."""
    response_meta: dict[str, Any] = {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "stateless": True,
    }
    client_version = request_meta.get("protocolVersion")
    if isinstance(client_version, str) and client_version.strip():
        response_meta["clientProtocolVersion"] = client_version.strip()

    client_caps = request_meta.get("clientCapabilities")
    if isinstance(client_caps, dict):
        response_meta["clientCapabilities"] = client_caps

    for passthrough_key in ("progressToken", "requestId"):
        val = request_meta.get(passthrough_key)
        if isinstance(val, (str, int)):
            response_meta[passthrough_key] = val

    return response_meta


class McpProtocolDispatcher:
    """Stateless MCP 2026-07-28 JSON-RPC 2.0 dispatcher pinned to a workspace root."""

    def __init__(
        self,
        allowed_workspace_root: Path | str,
        *,
        discover_ttl_ms: int = DEFAULT_DISCOVER_TTL_MS,
        cache_scope: str = DEFAULT_CACHE_SCOPE,
        http: AcademicHttpClient | None = None,
        rw_index: RetractionWatchIndex | None = None,
    ) -> None:
        self.allowed_workspace_root: Path = Path(allowed_workspace_root).resolve()
        self.discover_ttl_ms: int = int(discover_ttl_ms)
        self.cache_scope: str = str(cache_scope)
        self._http = http
        self._rw_index = rw_index
        self._tool_defs_by_name: dict[str, dict[str, Any]] = {
            t["name"]: t for t in get_tool_definitions()
        }

    def list_tools(self) -> list[dict[str, Any]]:
        """Return the 5 coarse-grained MCP tool descriptors."""
        return get_tool_definitions()

    def list_resources(self) -> list[dict[str, Any]]:
        """Return MCP Apps UI resource descriptors via lazy ``apps_ui`` delegation."""
        return _load_ui_resources_lazy()

    def build_discover_payload(self, request_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """Build the mandatory MCP 2026-07-28 ``server/discover`` response object."""
        return {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "serverInfo": {
                "name": "research-intel",
                "version": __version__,
                "title": "Research Intelligence Kit MCP Server",
            },
            "ttlMs": self.discover_ttl_ms,
            "cacheScope": self.cache_scope,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
                "elicitation": {"form": True, "url": False},
            },
            "tools": self.list_tools(),
            "resources": self.list_resources(),
            "_meta": _build_response_meta(request_meta or {}),
        }

    def handle_raw(self, raw_payload: str | bytes) -> dict[str, Any] | None:
        """Parse and dispatch a raw UTF-8 JSON-RPC 2.0 payload."""
        text = raw_payload.decode("utf-8-sig") if isinstance(raw_payload, bytes) else raw_payload
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            return jsonrpc_error(None, PARSE_ERROR, f"Parse error: {exc.msg}")
        return self.handle_request(parsed)

    def handle_request(self, request: Any) -> dict[str, Any] | None:
        """Statelessly dispatch a JSON-RPC 2.0 request object (no handshake required)."""
        if not isinstance(request, dict):
            return jsonrpc_error(None, INVALID_REQUEST, "JSON-RPC request must be a JSON object.")

        req_id = request.get("id")
        has_id = "id" in request

        if request.get("jsonrpc") != JSONRPC_VERSION:
            return jsonrpc_error(
                req_id,
                INVALID_REQUEST,
                f"Invalid JSON-RPC version {request.get('jsonrpc')!r}; expected '2.0'.",
            )

        method = request.get("method")
        if not isinstance(method, str) or not method.strip():
            return jsonrpc_error(
                req_id,
                INVALID_REQUEST,
                "JSON-RPC request requires a non-empty string 'method'.",
            )

        raw_params = request.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "JSON-RPC 'params' must be a JSON object when provided.",
            )

        # Explicitly reject deprecated MCP 2026-07-28 primitives (ADR-006)
        if method in DEPRECATED_METHODS:
            return jsonrpc_error(
                req_id,
                METHOD_NOT_FOUND,
                DEPRECATED_METHODS[method],
                data={
                    "deprecatedIn": MCP_PROTOCOL_VERSION,
                    "adr": "ADR-006",
                    "method": method,
                },
            )

        # JSON-RPC 2.0 notifications carry no id and expect no reply
        if not has_id and method.startswith("notifications/"):
            return None

        request_meta = _extract_request_meta(request, params)
        response_meta = _build_response_meta(request_meta)

        if method == "ping":
            return jsonrpc_result(req_id, {"ok": True, "_meta": response_meta})

        if method == "server/discover":
            return jsonrpc_result(req_id, self.build_discover_payload(request_meta))

        if method == "initialize":
            return jsonrpc_result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "serverInfo": {
                        "name": "research-intel",
                        "version": __version__,
                        "title": "Research Intelligence Kit MCP Server",
                    },
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "elicitation": {"form": True, "url": False},
                    },
                    "stateless": True,
                    "_meta": response_meta,
                },
            )

        if method == "tools/list":
            return jsonrpc_result(
                req_id,
                {
                    "tools": self.list_tools(),
                    "_meta": response_meta,
                },
            )

        if method == "tools/call":
            return self._handle_tools_call(req_id, params, response_meta)

        if method == "resources/list":
            return jsonrpc_result(
                req_id,
                {
                    "resources": self.list_resources(),
                    "_meta": response_meta,
                },
            )

        if method == "resources/read":
            return self._handle_resources_read(req_id, params, response_meta)

        if method == "elicitation/create":
            return self._handle_elicitation_create(req_id, params, response_meta)

        return jsonrpc_error(
            req_id,
            METHOD_NOT_FOUND,
            f"Method {method!r} is not supported by research-intel MCP {MCP_PROTOCOL_VERSION}.",
        )

    def _handle_tools_call(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or tool_name not in self._tool_defs_by_name:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                f"Unknown tool {tool_name!r}; expected one of {list(TOOL_NAMES)}.",
                data={"availableTools": list(TOOL_NAMES)},
            )

        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "tools/call 'arguments' must be a JSON object.",
            )

        allowed_props = set(self._tool_defs_by_name[tool_name]["inputSchema"]["properties"].keys())
        unknown_keys = sorted(k for k in arguments if k not in allowed_props)
        if unknown_keys:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                f"Unexpected argument(s) for tool {tool_name!r}: {unknown_keys}.",
                data={"unexpectedArguments": unknown_keys},
            )

        try:
            envelope = execute_tool(
                tool_name,
                arguments,
                allowed_workspace_root=self.allowed_workspace_root,
                http=self._http,
                rw_index=self._rw_index,
            )
        except Exception as exc:  # noqa: BLE001
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                f"Tool {tool_name!r} execution error: {type(exc).__name__}: {exc}",
            )

        envelope_dict = envelope.model_dump(mode="json")
        return jsonrpc_result(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(envelope_dict, ensure_ascii=False),
                    }
                ],
                "structuredContent": envelope_dict,
                "isError": not envelope.ok,
                "_meta": response_meta,
            },
        )

    def _handle_resources_read(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        uri = params.get("uri")
        expected_uri = _resolve_ui_resource_uri()
        if not isinstance(uri, str) or uri != expected_uri:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                f"Unknown resource URI {uri!r}; supported URI is {expected_uri!r}.",
                data={"supportedUris": [expected_uri]},
            )

        ws_arg = params.get("workspace_root")
        try:
            ws_path = validate_workspace_path(
                ws_arg,
                allowed_workspace_root=self.allowed_workspace_root,
            )
        except WorkspaceBoundaryError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "WORKSPACE_BOUNDARY_VIOLATION"},
            )

        try:
            html_content = _render_ui_resource_html_lazy(ws_path)
        except FileNotFoundError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                f"Workspace not found for UI resource: {exc}",
                data={"code": "WORKSPACE_NOT_FOUND"},
            )
        except Exception as exc:  # noqa: BLE001
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                f"Failed to render MCP Apps UI resource: {type(exc).__name__}: {exc}",
            )

        return jsonrpc_result(
            req_id,
            {
                "contents": [
                    {
                        "uri": expected_uri,
                        "mimeType": DEFAULT_UI_RESOURCE_MIME,
                        "text": html_content,
                    }
                ],
                "_meta": response_meta,
            },
        )

    def _handle_elicitation_create(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        mode = params.get("mode", "form")
        if mode != "form":
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                f"Unsupported elicitation mode {mode!r}; only structured 'form' mode is supported.",
            )

        message = params.get("message")
        if not isinstance(message, str) or not message.strip():
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "elicitation/create requires a non-empty string 'message'.",
            )

        requested_schema = params.get("requestedSchema")
        if requested_schema is None:
            action = str(params.get("action") or "workspace_operation")
            payload = build_confirmation_elicitation(
                action,
                message,
                require_rationale=bool(params.get("requireRationale", False)),
            )
        else:
            if not isinstance(requested_schema, dict) or requested_schema.get("type") != "object":
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    "elicitation/create 'requestedSchema' must be an object schema "
                    "with type='object'.",
                )
            props = requested_schema.get("properties")
            req_fields = requested_schema.get("required")
            if req_fields is not None and (
                not isinstance(req_fields, list) or not all(isinstance(r, str) for r in req_fields)
            ):
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    "requestedSchema.required must be a list of field names.",
                )
            try:
                payload = build_form_elicitation(
                    message,
                    props if isinstance(props, dict) else {},
                    required=req_fields,
                    title=requested_schema.get("title")
                    if isinstance(requested_schema.get("title"), str)
                    else None,
                )
            except ValueError as exc:
                return jsonrpc_error(req_id, INVALID_PARAMS, str(exc))

        return jsonrpc_result(
            req_id,
            {
                "status": "pending_client_confirmation",
                **payload,
                "_meta": response_meta,
            },
        )


__all__ = [
    "DEFAULT_CACHE_SCOPE",
    "DEFAULT_DISCOVER_TTL_MS",
    "DEFAULT_UI_RESOURCE_MIME",
    "DEFAULT_UI_RESOURCE_URI",
    "DEPRECATED_METHODS",
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "JSONRPC_VERSION",
    "MCP_PROTOCOL_VERSION",
    "METHOD_NOT_FOUND",
    "McpProtocolDispatcher",
    "PARSE_ERROR",
    "build_confirmation_elicitation",
    "build_form_elicitation",
    "jsonrpc_error",
    "jsonrpc_result",
]
