"""Stateless MCP 2026-07-28 JSON-RPC 2.0 protocol dispatcher (ADR-006).

Implements:
- Stateless ``_meta`` handling supporting canonical SEP-2575 ``io.modelcontextprotocol/*``
  keys alongside backward-compatible bare keys with bounded ``clientCapabilities``.
- Mandatory ``server/discover`` RPC plus SEP-2549 ``ttlMs`` / ``cacheScope`` (``"private"``)
  metadata across ``server/discover``, ``tools/list``, ``resources/list``, ``resources/read``,
  ``skills/list``, ``skills/get``, ``tasks/list``, and ``tasks/get``.
- SEP-2322 ``resultType`` (``"complete"`` / ``"input_required"``) & MRTR helper alongside
  backward-compatible ``elicitation/create`` Form-mode confirmation payloads.
- MCP Apps (``io.modelcontextprotocol/ui``), SEP-2640 Skills (``io.modelcontextprotocol/skills``),
  and SEP-2663 Async Tasks (``io.modelcontextprotocol/tasks``) capability advertisement and RPCs.
- Explicit rejection (JSON-RPC ``-32601``) of deprecated MCP ``2026-07-28`` primitives:
  ``roots/list``, ``sampling/createMessage``, ``logging/setLevel``.
"""

from __future__ import annotations

import base64
import html
import json
import logging
import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from research_intel import __version__
from research_intel.core.cli_envelope import sanitize_json_value
from research_intel.core.security import PathEscapeError, redact_secrets, resolve_safe_path
from research_intel.mcp.tools import (
    MAX_QUERY_LENGTH,
    TOOL_NAMES,
    WorkspaceBoundaryError,
    execute_tool,
    get_tool_definitions,
    open_confined_workspace,
)

if TYPE_CHECKING:
    from research_intel.discovery.http_client import AcademicHttpClient
    from research_intel.verify.retraction import RetractionWatchIndex

_logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2026-07-28"
DEFAULT_DISCOVER_TTL_MS = 300_000
DEFAULT_CACHE_SCOPE = "private"
VALID_CACHE_SCOPES: frozenset[str] = frozenset({"public", "private"})

DEFAULT_UI_RESOURCE_URI = "ui://research-intel/evidence-explorer"
DEFAULT_UI_RESOURCE_MIME = "text/html;profile=mcp-app"
MCP_UI_EXTENSION_ID = "io.modelcontextprotocol/ui"
MCP_SKILLS_EXTENSION_ID = "io.modelcontextprotocol/skills"
MCP_TASKS_EXTENSION_ID = "io.modelcontextprotocol/tasks"

SKILL_URI_PREFIX = "skill://"
SKILL_RESOURCE_MIME = "text/markdown; charset=utf-8"
WORKSPACE_URI_PREFIX = "ri://workspace/"
WORKSPACE_RESOURCE_TEMPLATE_URI = "ri://workspace/{section}"
WORKSPACE_RESOURCE_MIME = "application/json"
WORKSPACE_RESOURCE_SECTIONS: tuple[str, ...] = (
    "status",
    "gates",
    "catalog",
    "claims",
    "synthesis-graph",
)
PROMPT_NAMES: tuple[str, ...] = (
    "prisma-triage",
    "audit-claims",
    "peer-review",
    "tubitak-2209a-check",
)
_KEBAB_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")
_SKILL_REF_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
_SKILL_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_CALL_YEAR_RE = re.compile(r"^[0-9]{4}$")

_MCP_TASK_STATUS_MAP: dict[str, str] = {
    "pending": "working",
    "running": "working",
    "passed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}
VALID_MCP_TASK_STATUSES: frozenset[str] = frozenset(
    {"working", "completed", "failed", "cancelled"}
)

META_PROTOCOL_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO_KEY = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
META_PROGRESS_TOKEN_KEY = "io.modelcontextprotocol/progressToken"
META_REQUEST_ID_KEY = "io.modelcontextprotocol/requestId"

MAX_CLIENT_CAPABILITIES_BYTES = 4096
MAX_CLIENT_CAPABILITIES_DEPTH = 8
MAX_CLIENT_INFO_BYTES = 1024
MAX_META_SCALAR_LEN = 256

RESULT_TYPE_COMPLETE = "complete"
RESULT_TYPE_INPUT_REQUIRED = "input_required"

JSONRPC_VERSION = "2.0"
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH_ERROR = -32020
UNSUPPORTED_PROTOCOL_VERSION_ERROR = -32022
MAX_JSON_NESTING_DEPTH = 64


def exceeds_json_depth(text: str, max_depth: int = MAX_JSON_NESTING_DEPTH) -> bool:
    """Return True if raw JSON text nests objects/arrays deeper than ``max_depth``."""
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                return True
        elif ch in "}]":
            if depth > 0:
                depth -= 1
    return False


def redact_recursive(value: Any, *, _depth: int = 0, max_depth: int = 32) -> Any:
    """Recursively redact secrets and sanitize non-finite floats across JSON structures."""
    if _depth > max_depth:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {
            redact_secrets(str(k)): redact_recursive(v, _depth=_depth + 1, max_depth=max_depth)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_recursive(v, _depth=_depth + 1, max_depth=max_depth) for v in value]
    return value


def dumps_json_strict(
    payload: Any,
    *,
    separators: tuple[str, str] | None = None,
) -> str:
    """Serialize ``payload`` as strict RFC 8259 JSON (``allow_nan=False``, NaN/Inf -> null)."""
    sanitized = sanitize_json_value(payload)
    if separators is not None:
        return json.dumps(
            sanitized,
            ensure_ascii=False,
            allow_nan=False,
            separators=separators,
        )
    return json.dumps(sanitized, ensure_ascii=False, allow_nan=False)


def _object_depth(value: Any, *, _depth: int = 0, limit: int = 16) -> int:
    if _depth > limit:
        return _depth
    if isinstance(value, dict):
        if not value:
            return _depth + 1
        return max(_object_depth(v, _depth=_depth + 1, limit=limit) for v in value.values())
    if isinstance(value, list):
        if not value:
            return _depth + 1
        return max(_object_depth(v, _depth=_depth + 1, limit=limit) for v in value)
    return _depth


def _bound_meta_dict(
    raw: dict[str, Any],
    *,
    max_bytes: int,
    max_depth: int,
) -> dict[str, Any]:
    """Sanitize, redact, and enforce size/depth caps on echoed client ``_meta`` dicts."""
    if _object_depth(raw, limit=max_depth) > max_depth:
        return {"_truncated": True, "maxBytes": max_bytes, "reason": "max_depth_exceeded"}
    cleaned = redact_recursive(sanitize_json_value(raw), max_depth=max_depth)
    if not isinstance(cleaned, dict):
        return {"_truncated": True, "maxBytes": max_bytes}
    encoded_len = len(dumps_json_strict(cleaned, separators=(",", ":")).encode("utf-8"))
    if encoded_len > max_bytes:
        return {"_truncated": True, "maxBytes": max_bytes}
    return cleaned


DEPRECATED_METHODS: dict[str, str] = {
    "roots/list": (
        "Method 'roots/list' is deprecated in MCP 2026-07-28 (ADR-006); workspace "
        "boundaries are enforced server-side via allowed_workspace_root."
    ),
    "sampling/createMessage": (
        "Method 'sampling/createMessage' is deprecated in MCP 2026-07-28 (ADR-006); "
        "the Layer 0 research-intel kernel performs zero LLM calls."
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
        "result": sanitize_json_value(result),
    }


def jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response dictionary with recursive secret redaction."""
    err_obj: dict[str, Any] = {
        "code": int(code),
        "message": redact_secrets(message),
    }
    if data is not None:
        err_obj["data"] = redact_recursive(data)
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


def encode_mrtr_request_state(state: dict[str, Any]) -> str:
    """Encode an opaque URL-safe stateless MRTR ``requestState`` token (SEP-2322)."""
    raw = dumps_json_strict(redact_recursive(state), separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_mrtr_request_state(token: str) -> dict[str, Any]:
    """Decode an opaque MRTR ``requestState`` token produced by ``encode_mrtr_request_state``."""
    if not isinstance(token, str) or not token.strip():
        raise ValueError("MRTR requestState token must be a non-empty string.")
    padded = token.strip() + "=" * (-len(token.strip()) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        obj = json.loads(decoded)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Invalid MRTR requestState token.") from exc
    if not isinstance(obj, dict):
        raise ValueError("Decoded MRTR requestState must be a JSON object.")
    return obj


def build_mrtr_input_required(
    action: str,
    message: str,
    *,
    fields: dict[str, dict[str, Any]] | None = None,
    required: list[str] | None = None,
    require_rationale: bool = False,
    request_state: dict[str, Any] | str | None = None,
    input_id: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Build an MCP 2026-07-28 SEP-2322 Multi Round-Trip Request ``input_required`` payload."""
    if fields is not None:
        elicitation = build_form_elicitation(
            message,
            fields,
            required=required,
            title=title or f"Confirm Action: {action}",
        )
    else:
        elicitation = build_confirmation_elicitation(
            action,
            message,
            require_rationale=require_rationale,
        )

    cleaned_action = action.strip() or "workspace_operation"
    req_input_id = (input_id or f"input-{cleaned_action}").strip()
    if isinstance(request_state, str) and request_state.strip():
        opaque_state = request_state.strip()
    elif isinstance(request_state, dict):
        opaque_state = encode_mrtr_request_state(request_state)
    else:
        opaque_state = encode_mrtr_request_state(
            {
                "action": cleaned_action,
                "inputId": req_input_id,
                "protocolVersion": MCP_PROTOCOL_VERSION,
            }
        )

    return {
        "resultType": RESULT_TYPE_INPUT_REQUIRED,
        "inputRequests": [
            {
                "id": req_input_id,
                "kind": "elicitation",
                "mode": elicitation["mode"],
                "message": elicitation["message"],
                "requestedSchema": elicitation["requestedSchema"],
            }
        ],
        "requestState": opaque_state,
    }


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


def _render_ui_resource_html_lazy(
    workspace_root: Path,
    *,
    allowed_workspace_root: Path | None = None,
) -> str:
    """Lazy-import ``apps_ui.render_evidence_explorer_html`` with safe offline fallback."""
    try:
        from research_intel.mcp.apps_ui import render_evidence_explorer_html
    except ModuleNotFoundError as exc:
        if exc.name == "research_intel.mcp.apps_ui":
            safe_name = html.escape(workspace_root.name, quote=True)
            return (
                "<!doctype html>\n"
                '<html lang="en">\n'
                '<head><meta charset="utf-8">'
                "<title>Research Intelligence Evidence Explorer</title></head>\n"
                f"<body><h1>Evidence Explorer</h1><p>Workspace: {safe_name}</p></body>\n"
                "</html>\n"
            )
        raise
    return str(
        render_evidence_explorer_html(
            workspace_root,
            allowed_workspace_root=allowed_workspace_root,
        )
    )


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
    """Propagate safe, bounded stateless ``_meta`` metadata onto every MCP response.

    Emits canonical SEP-2575 ``io.modelcontextprotocol/*`` keys alongside backward-compatible
    bare keys while bounding client-supplied capability/info dicts against amplification.
    """
    response_meta: dict[str, Any] = {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        META_PROTOCOL_VERSION_KEY: MCP_PROTOCOL_VERSION,
        "stateless": True,
    }

    client_version = request_meta.get(META_PROTOCOL_VERSION_KEY)
    if not isinstance(client_version, str) or not client_version.strip():
        client_version = request_meta.get("protocolVersion")
    if isinstance(client_version, str) and client_version.strip():
        cleaned_ver = redact_secrets(client_version.strip()[:64])
        response_meta["clientProtocolVersion"] = cleaned_ver

    raw_client_caps = request_meta.get(META_CLIENT_CAPABILITIES_KEY)
    if not isinstance(raw_client_caps, dict):
        raw_client_caps = request_meta.get("clientCapabilities")
    if isinstance(raw_client_caps, dict):
        bounded_caps = _bound_meta_dict(
            raw_client_caps,
            max_bytes=MAX_CLIENT_CAPABILITIES_BYTES,
            max_depth=MAX_CLIENT_CAPABILITIES_DEPTH,
        )
        response_meta["clientCapabilities"] = bounded_caps
        response_meta[META_CLIENT_CAPABILITIES_KEY] = bounded_caps

    raw_client_info = request_meta.get(META_CLIENT_INFO_KEY)
    if not isinstance(raw_client_info, dict):
        raw_client_info = request_meta.get("clientInfo")
    if isinstance(raw_client_info, dict):
        bounded_info = _bound_meta_dict(
            raw_client_info,
            max_bytes=MAX_CLIENT_INFO_BYTES,
            max_depth=4,
        )
        response_meta[META_CLIENT_INFO_KEY] = bounded_info

    for bare_key, canonical_key in (
        ("progressToken", META_PROGRESS_TOKEN_KEY),
        ("requestId", META_REQUEST_ID_KEY),
    ):
        val = request_meta.get(canonical_key)
        if val is None or isinstance(val, bool) or not isinstance(val, (str, int)):
            val = request_meta.get(bare_key)
        if isinstance(val, bool):
            continue
        if isinstance(val, str):
            cleaned_val = redact_secrets(val[:MAX_META_SCALAR_LEN])
            response_meta[bare_key] = cleaned_val
        elif isinstance(val, int):
            response_meta[bare_key] = val

    return response_meta


def _matches_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return False


def _validate_value_against_schema(
    arg_name: str,
    value: Any,
    prop_schema: dict[str, Any],
) -> str | None:
    raw_type = prop_schema.get("type")
    if raw_type is not None:
        allowed_types = [raw_type] if isinstance(raw_type, str) else list(raw_type)
        if not any(_matches_json_type(value, t) for t in allowed_types):
            return (
                f"Argument {arg_name!r} has invalid type {type(value).__name__}; "
                f"expected {allowed_types}."
            )

    if value is None:
        return None

    if "enum" in prop_schema and value not in prop_schema["enum"]:
        return f"Argument {arg_name!r} must be one of {prop_schema['enum']}."

    if isinstance(value, str):
        min_len = prop_schema.get("minLength")
        if isinstance(min_len, int) and len(value) < min_len:
            return f"Argument {arg_name!r} length must be >= {min_len}."
        max_len = prop_schema.get("maxLength")
        if arg_name == "query" and max_len is None:
            max_len = MAX_QUERY_LENGTH
        if isinstance(max_len, int) and len(value) > max_len:
            return f"Argument {arg_name!r} length must be <= {max_len}."

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = prop_schema.get("minimum")
        if isinstance(minimum, (int, float)) and value < minimum:
            return f"Argument {arg_name!r} must be >= {minimum}."
        maximum = prop_schema.get("maximum")
        if isinstance(maximum, (int, float)) and value > maximum:
            return f"Argument {arg_name!r} must be <= {maximum}."

    if isinstance(value, list):
        min_items = prop_schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            return f"Argument {arg_name!r} must contain at least {min_items} item(s)."
        max_items = prop_schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            return f"Argument {arg_name!r} must contain at most {max_items} item(s)."
        if isinstance(prop_schema.get("items"), dict):
            item_schema = prop_schema["items"]
            for idx, item in enumerate(value):
                item_err = _validate_value_against_schema(
                    f"{arg_name}[{idx}]", item, item_schema
                )
                if item_err is not None:
                    return item_err

    if isinstance(value, dict) and isinstance(prop_schema.get("properties"), dict):
        nested_props: dict[str, Any] = prop_schema["properties"]
        nested_req = list(prop_schema.get("required") or [])
        missing_nested = [r for r in nested_req if r not in value or value[r] is None]
        if missing_nested:
            return f"Missing required nested field(s) in {arg_name!r}: {missing_nested}."
        if prop_schema.get("additionalProperties") is False:
            extra_nested = sorted(k for k in value if k not in nested_props)
            if extra_nested:
                return f"Unexpected nested field(s) in {arg_name!r}: {extra_nested}."
        for sub_k, sub_v in value.items():
            sub_schema = nested_props.get(sub_k)
            if isinstance(sub_schema, dict):
                sub_err = _validate_value_against_schema(
                    f"{arg_name}.{sub_k}", sub_v, sub_schema
                )
                if sub_err is not None:
                    return sub_err

    return None


def _validate_tool_arguments(
    tool_name: str,
    schema: dict[str, Any],
    arguments: dict[str, Any],
) -> str | None:
    properties: dict[str, dict[str, Any]] = schema.get("properties", {})
    required_fields: list[str] = list(schema.get("required") or [])

    missing = [req for req in required_fields if req not in arguments or arguments[req] is None]
    if missing:
        return f"Missing required argument(s) for tool {tool_name!r}: {missing}."

    for key, val in arguments.items():
        prop_schema = properties.get(key)
        if prop_schema is None:
            continue
        err = _validate_value_against_schema(key, val, prop_schema)
        if err is not None:
            return err

    return None


def _is_valid_jsonrpc_id(req_id: Any) -> bool:
    if isinstance(req_id, bool):
        return False
    if req_id is None:
        return True
    if isinstance(req_id, (str, int)):
        return True
    if isinstance(req_id, float):
        return math.isfinite(req_id)
    return False


def _locate_skills_root(explicit_root: Path | None = None) -> Path | None:
    """Locate canonical read-only flat ``.agents/skills`` directory (source or wheel bundle)."""
    if explicit_root is not None:
        raw = Path(explicit_root)
        if raw.is_symlink():
            return None
        resolved = raw.resolve()
        return resolved if resolved.is_dir() else None

    candidates: list[Path] = []
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidates.append(parent / ".agents" / "skills")

    try:
        from research_intel.core.cli_helpers import bundled_assets_root

        bundled = bundled_assets_root()
        if bundled is not None:
            candidates.append(bundled / ".agents" / "skills")
    except Exception:  # noqa: BLE001
        pass

    cwd = Path.cwd().resolve()
    candidates.append(cwd / ".agents" / "skills")
    for parent in cwd.parents:
        candidates.append(parent / ".agents" / "skills")

    seen: set[Path] = set()
    for cand in candidates:
        if cand.is_symlink():
            continue
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        # Ensure directory contains at least one canonical flat SKILL.md
        try:
            has_skill = any(
                not entry.is_symlink()
                and entry.is_dir()
                and not (entry / "SKILL.md").is_symlink()
                and (entry / "SKILL.md").is_file()
                for entry in resolved.iterdir()
            )
        except OSError:
            continue
        if has_skill:
            return resolved
    return None


def _parse_skill_frontmatter_safe(text: str) -> dict[str, Any]:
    """Parse YAML frontmatter from ``SKILL.md`` using bounded safe YAML loader."""
    match = _SKILL_FRONTMATTER_RE.match(text)
    if match is None:
        return {}
    try:
        from research_intel.core.io_utils import safe_load_yaml

        loaded = safe_load_yaml(match.group(1))
    except Exception:  # noqa: BLE001
        return {}
    return dict(loaded) if isinstance(loaded, dict) else {}


def _validate_skill_name(raw: Any) -> str:
    """Validate a strict kebab-case SEP-2640 skill name, rejecting any path traversal."""
    if not isinstance(raw, str):
        raise ValueError("Skill 'name' must be a non-empty kebab-case string.")
    cleaned = raw.strip()
    if (
        not cleaned
        or len(cleaned) > 64
        or "\x00" in cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _KEBAB_SKILL_NAME_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid or unsafe skill name {raw!r}; expected flat kebab-case.")
    return cleaned


def _validate_skill_reference_name(raw: Any) -> str:
    """Validate a strict flat kebab-case ``references/<name>.md`` filename."""
    if not isinstance(raw, str):
        raise ValueError("Skill reference name must be a non-empty Markdown filename.")
    cleaned = raw.strip()
    if (
        not cleaned
        or len(cleaned) > 128
        or "\x00" in cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SKILL_REF_NAME_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid or unsafe skill reference filename {raw!r}.")
    return cleaned


def _list_skill_references(
    skill_dir: Path,
    skill_name: str,
    *,
    include_content: bool = False,
) -> list[dict[str, Any]]:
    """Return path-confined, non-symlink ``references/*.md`` descriptors for one skill."""
    refs_dir = skill_dir / "references"
    if refs_dir.is_symlink() or not refs_dir.is_dir():
        return []
    try:
        refs_root = resolve_safe_path(skill_dir, "references")
    except PathEscapeError:
        return []

    items: list[dict[str, Any]] = []
    for entry in sorted(refs_root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file():
            continue
        if not _SKILL_REF_NAME_RE.match(entry.name):
            continue
        try:
            confined = resolve_safe_path(refs_root, entry.name)
            st = confined.stat()
        except (PathEscapeError, OSError):
            continue
        ref_obj: dict[str, Any] = {
            "name": entry.name,
            "path": f"references/{entry.name}",
            "uri": f"{SKILL_URI_PREFIX}{skill_name}/references/{entry.name}",
            "mimeType": SKILL_RESOURCE_MIME,
            "sizeBytes": int(st.st_size),
        }
        if include_content:
            try:
                ref_obj["content"] = confined.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        items.append(ref_obj)
    return items


def _discover_canonical_skills(
    skills_root: Path | None,
    *,
    cache_scope: str,
    ttl_ms: int,
) -> list[dict[str, Any]]:
    """Discover all canonical flat skills under ``skills_root`` with SEP-2640 descriptors."""
    root = _locate_skills_root(skills_root)
    if root is None:
        return []

    skills: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not _KEBAB_SKILL_NAME_RE.match(entry.name):
            continue
        raw_skill_dir = root / entry.name
        if raw_skill_dir.is_symlink():
            continue
        try:
            skill_dir = resolve_safe_path(root, entry.name)
        except PathEscapeError:
            continue
        raw_skill_md = skill_dir / "SKILL.md"
        if raw_skill_md.is_symlink():
            continue
        try:
            skill_md = resolve_safe_path(skill_dir, "SKILL.md")
        except PathEscapeError:
            continue
        if skill_dir.is_symlink() or skill_md.is_symlink() or not skill_md.is_file():
            continue
        try:
            raw_text = skill_md.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        fm = _parse_skill_frontmatter_safe(raw_text)
        fm_name = str(fm.get("name") or entry.name).strip()
        if fm_name != entry.name:
            continue
        desc = str(fm.get("description") or "").strip()
        descriptor: dict[str, Any] = {
            "name": entry.name,
            "description": desc,
            "uri": f"{SKILL_URI_PREFIX}{entry.name}",
            "mimeType": SKILL_RESOURCE_MIME,
            "cacheScope": cache_scope,
            "ttlMs": ttl_ms,
        }
        if isinstance(fm.get("license"), str) and fm["license"].strip():
            descriptor["license"] = fm["license"].strip()
        if isinstance(fm.get("compatibility"), str) and fm["compatibility"].strip():
            descriptor["compatibility"] = fm["compatibility"].strip()
        if isinstance(fm.get("metadata"), dict):
            descriptor["metadata"] = redact_recursive(fm["metadata"])
        skills.append(descriptor)
    return skills


def _read_skill_bundle(
    skills_root: Path | None,
    skill_name: str,
    *,
    include_references: bool = False,
) -> dict[str, Any]:
    """Read path-confined ``SKILL.md`` and ``references/*.md`` listing for one validated skill."""
    safe_name = _validate_skill_name(skill_name)
    root = _locate_skills_root(skills_root)
    if root is None:
        raise FileNotFoundError("Canonical skills directory '.agents/skills' was not found.")

    raw_dir = root / safe_name
    if raw_dir.is_symlink():
        raise ValueError(f"Symlinked skill directory rejected: {safe_name!r}")
    skill_dir = resolve_safe_path(root, safe_name)
    if not skill_dir.is_dir():
        raise FileNotFoundError(f"Skill {safe_name!r} not found.")

    raw_md = skill_dir / "SKILL.md"
    if raw_md.is_symlink():
        raise ValueError(f"Symlinked SKILL.md rejected for skill {safe_name!r}.")
    skill_md = resolve_safe_path(skill_dir, "SKILL.md")
    if not skill_md.is_file():
        raise FileNotFoundError(f"SKILL.md not found for skill {safe_name!r}.")

    content = skill_md.read_text(encoding="utf-8")
    fm = _parse_skill_frontmatter_safe(content)
    refs = _list_skill_references(skill_dir, safe_name, include_content=include_references)
    return {
        "name": safe_name,
        "uri": f"{SKILL_URI_PREFIX}{safe_name}",
        "description": str(fm.get("description") or "").strip(),
        "mimeType": SKILL_RESOURCE_MIME,
        "content": content,
        "frontmatter": redact_recursive(fm),
        "references": refs,
    }


def _read_skill_reference(
    skills_root: Path | None,
    skill_name: str,
    ref_filename: str,
) -> tuple[str, str]:
    """Read one path-confined ``references/<ref_filename>`` file for a validated skill."""
    safe_name = _validate_skill_name(skill_name)
    safe_ref = _validate_skill_reference_name(ref_filename)
    root = _locate_skills_root(skills_root)
    if root is None:
        raise FileNotFoundError("Canonical skills directory '.agents/skills' was not found.")

    raw_dir = root / safe_name
    if raw_dir.is_symlink():
        raise ValueError(f"Symlinked skill directory rejected: {safe_name!r}")
    skill_dir = resolve_safe_path(root, safe_name)
    if not skill_dir.is_dir():
        raise FileNotFoundError(f"Skill {safe_name!r} not found.")

    raw_refs = skill_dir / "references"
    if raw_refs.is_symlink():
        raise ValueError(f"Symlinked references directory rejected for skill {safe_name!r}.")
    refs_dir = resolve_safe_path(skill_dir, "references")
    if not refs_dir.is_dir():
        raise FileNotFoundError(f"Skill {safe_name!r} has no references directory.")

    raw_ref_file = refs_dir / safe_ref
    if raw_ref_file.is_symlink():
        raise ValueError(f"Symlinked reference file rejected: {safe_ref!r}")
    ref_path = resolve_safe_path(refs_dir, safe_ref)
    if not ref_path.is_file():
        raise FileNotFoundError(f"Reference {safe_ref!r} not found for skill {safe_name!r}.")

    uri = f"{SKILL_URI_PREFIX}{safe_name}/references/{safe_ref}"
    return uri, ref_path.read_text(encoding="utf-8")


def _batch_run_to_mcp_task(run: Any) -> dict[str, Any]:
    """Map a ``BatchRunState`` checkpoint into an MCP SEP-2663 task object."""
    steps = list(getattr(run, "steps", []) or [])
    is_mcp_cancelled = any(
        isinstance(getattr(s, "summary", None), dict) and bool(s.summary.get("cancelled_by_mcp"))
        for s in steps
    )
    raw_status = str(getattr(run, "status", "pending")).strip().lower()
    mcp_status = (
        "cancelled" if is_mcp_cancelled else _MCP_TASK_STATUS_MAP.get(raw_status, "working")
    )

    total_steps = len(steps)
    completed_steps = sum(
        1 for s in steps if getattr(s, "status", "pending") in {"passed", "failed", "skipped"}
    )
    if total_steps > 0:
        percent = round((completed_steps / total_steps) * 100.0, 2)
    else:
        percent = 100.0 if mcp_status in {"completed", "failed", "cancelled"} else 0.0

    step_summaries: list[dict[str, Any]] = []
    for s in steps:
        err_val = getattr(s, "error", None)
        step_summaries.append(
            {
                "stepId": str(getattr(s, "step_id", "")),
                "kind": str(getattr(s, "kind", "")),
                "status": str(getattr(s, "status", "pending")),
                "exitCode": getattr(s, "exit_code", None),
                "durationMs": float(getattr(s, "duration_ms", 0.0) or 0.0),
                "required": bool(getattr(s, "required", True)),
                "error": redact_secrets(str(err_val)) if err_val else None,
            }
        )

    started_at = str(getattr(run, "started_at", ""))
    finished_at = getattr(run, "finished_at", None)
    updated_at = str(finished_at) if finished_at else started_at
    exit_code = int(getattr(run, "exit_code", 0))

    task_result: dict[str, Any] | None = None
    task_error: dict[str, Any] | None = None
    if mcp_status == "completed":
        task_result = {
            "batchName": str(getattr(run, "batch_name", "")),
            "exitCode": exit_code,
            "specSha256": str(getattr(run, "spec_sha256", "")),
            "resumed": bool(getattr(run, "resumed", False)),
            "provenanceEventId": getattr(run, "provenance_event_id", None),
            "steps": step_summaries,
        }
    elif mcp_status == "failed":
        failed_steps = [s for s in step_summaries if s["status"] == "failed"]
        err_msg = (
            "; ".join(f"{s['stepId']}: {s['error'] or 'failed'}" for s in failed_steps)
            or f"Batch task '{getattr(run, 'run_id', '')}' failed with exit code {exit_code}."
        )
        task_error = {
            "code": "BATCH_TASK_FAILED",
            "exitCode": exit_code,
            "message": redact_secrets(err_msg),
            "failedSteps": failed_steps,
        }

    payload: dict[str, Any] = {
        "taskId": str(getattr(run, "run_id", "")),
        "name": str(getattr(run, "batch_name", "")),
        "status": mcp_status,
        "progress": {
            "completed": completed_steps,
            "total": total_steps,
            "percent": percent,
        },
        "createdAt": started_at,
        "updatedAt": updated_at,
        "resumed": bool(getattr(run, "resumed", False)),
        "result": task_result,
        "error": task_error,
    }
    redacted: dict[str, Any] = redact_recursive(payload)
    return redacted


_PROMPT_DEFINITIONS: dict[str, dict[str, Any]] = {
    "prisma-triage": {
        "name": "prisma-triage",
        "title": "PRISMA 2020 Dual-Screening Triage",
        "description": (
            "Run isolated PRISMA 2020 dual-screener packet preparation, triage, and "
            "human tie-break verification using SAFE priority screening."
        ),
        "arguments": [
            {
                "name": "stage",
                "description": "Screening stage: 'title_abstract' or 'full_text'.",
                "required": True,
                "enum": ["title_abstract", "full_text"],
            },
            {
                "name": "slot",
                "description": "Isolated screener slot: 'a' or 'b' (default: 'a').",
                "required": False,
                "default": "a",
                "enum": ["a", "b"],
            },
            {
                "name": "prioritize",
                "description": "Enable leak-free SAFE priority ranking: 'true' or 'false'.",
                "required": False,
                "default": "false",
                "enum": ["true", "false"],
            },
        ],
    },
    "audit-claims": {
        "name": "audit-claims",
        "title": "Layer B Claim Entailment & Drift Audit",
        "description": (
            "Execute context-isolated Layer B claim entailment, 4-class citation context "
            "auditing, and zero-LLM claim-drift checks across the workspace."
        ),
        "arguments": [
            {
                "name": "strict",
                "description": "Fail closed on warnings and split verdicts ('true' or 'false').",
                "required": False,
                "default": "true",
                "enum": ["true", "false"],
            },
            {
                "name": "scope",
                "description": (
                    "Audit focus: 'all', 'entailment', 'citation-context', or 'claim-drift'."
                ),
                "required": False,
                "default": "all",
                "enum": ["all", "entailment", "citation-context", "claim-drift"],
            },
        ],
    },
    "peer-review": {
        "name": "peer-review",
        "title": "3-Persona Adversarial Peer Review",
        "description": (
            "Run Layer 0 writing/forensic safety floor followed by 3-Persona adversarial "
            "peer review (method-reviewer) on a workspace manuscript draft."
        ),
        "arguments": [
            {
                "name": "manuscript_path",
                "description": (
                    "Relative path to the manuscript Markdown file inside outputs/ "
                    "(e.g. 'outputs/drafts/manuscript.md')."
                ),
                "required": True,
                "maxLength": 256,
            },
            {
                "name": "locale",
                "description": "Review report language: 'tr' or 'en' (default: 'en').",
                "required": False,
                "default": "en",
                "enum": ["tr", "en"],
            },
        ],
    },
    "tubitak-2209a-check": {
        "name": "tubitak-2209a-check",
        "title": "TÜBİTAK 2209-A Compliance & TYBS Gate Audit",
        "description": (
            "Validate active TÜBİTAK 2209-A call rules, 4-item budget and 100% work-package "
            "closure, brand-ban compliance, ÜYZ disclosure, and CG1..CG5 gates."
        ),
        "arguments": [
            {
                "name": "stage",
                "description": (
                    "2209-A workflow stage: 'proposal', 'tybs', or 'final-report' "
                    "(default: 'tybs')."
                ),
                "required": False,
                "default": "tybs",
                "enum": ["proposal", "tybs", "final-report"],
            },
            {
                "name": "call_year",
                "description": "Target 4-digit call year (default: '2026').",
                "required": False,
                "default": "2026",
            },
        ],
    },
}


def _list_prompt_descriptors() -> list[dict[str, Any]]:
    """Return MCP 2026-07-28 ``prompts/list`` descriptors for all 4 native prompt templates."""
    prompts: list[dict[str, Any]] = []
    for name in PROMPT_NAMES:
        spec = _PROMPT_DEFINITIONS[name]
        prompts.append(
            {
                "name": spec["name"],
                "title": spec["title"],
                "description": spec["description"],
                "arguments": [
                    {
                        "name": arg["name"],
                        "description": arg["description"],
                        "required": bool(arg.get("required", False)),
                    }
                    for arg in spec["arguments"]
                ],
            }
        )
    return prompts


def _validate_and_render_prompt(
    name: str,
    raw_arguments: Any,
) -> tuple[dict[str, Any] | None, tuple[str, str, dict[str, Any]] | None]:
    """Validate ``prompts/get`` arguments and render deterministic prompt messages."""
    spec = _PROMPT_DEFINITIONS.get(name)
    if spec is None:
        return None, (
            f"Unknown prompt {name!r}; expected one of {list(PROMPT_NAMES)}.",
            "PROMPT_NOT_FOUND",
            {"availablePrompts": list(PROMPT_NAMES)},
        )

    if raw_arguments is None:
        arguments: dict[str, Any] = {}
    elif isinstance(raw_arguments, dict):
        arguments = raw_arguments
    else:
        return None, (
            "prompts/get 'arguments' must be a JSON object when provided.",
            "INVALID_PROMPT_ARGUMENTS",
            {},
        )

    arg_specs = {a["name"]: a for a in spec["arguments"]}
    unknown = sorted(k for k in arguments if k not in arg_specs)
    if unknown:
        return None, (
            f"Unexpected argument(s) for prompt {name!r}: {unknown}.",
            "UNEXPECTED_PROMPT_ARGUMENTS",
            {"unexpectedArguments": unknown, "allowedArguments": sorted(arg_specs.keys())},
        )

    resolved: dict[str, str] = {}
    missing_req: list[str] = []
    for arg_name, arg_spec in arg_specs.items():
        if arg_name not in arguments or arguments[arg_name] is None:
            if arg_spec.get("required"):
                missing_req.append(arg_name)
                continue
            resolved[arg_name] = str(arg_spec.get("default", ""))
            continue
        raw_val = arguments[arg_name]
        if not isinstance(raw_val, str):
            return None, (
                f"Prompt argument {arg_name!r} for {name!r} must be a string.",
                "INVALID_PROMPT_ARGUMENT",
                {"argument": arg_name},
            )
        cleaned = raw_val.strip()
        if not cleaned:
            if arg_spec.get("required"):
                missing_req.append(arg_name)
                continue
            resolved[arg_name] = str(arg_spec.get("default", ""))
            continue
        max_len = arg_spec.get("maxLength")
        if isinstance(max_len, int) and len(cleaned) > max_len:
            return None, (
                f"Prompt argument {arg_name!r} exceeds maximum length of {max_len} characters.",
                "INVALID_PROMPT_ARGUMENT",
                {"argument": arg_name},
            )
        allowed_enum = arg_spec.get("enum")
        if isinstance(allowed_enum, list) and cleaned not in allowed_enum:
            return None, (
                f"Prompt argument {arg_name!r} must be one of {allowed_enum}, got {cleaned!r}.",
                "INVALID_PROMPT_ARGUMENT",
                {"argument": arg_name, "allowedValues": allowed_enum},
            )
        if name == "peer-review" and arg_name == "manuscript_path":
            if (
                "\x00" in cleaned
                or ".." in cleaned.replace("\\", "/").split("/")
                or cleaned.startswith(("/", "\\"))
                or re.match(r"^[A-Za-z]:", cleaned) is not None
            ):
                return None, (
                    "Prompt argument 'manuscript_path' must be a safe relative workspace path.",
                    "INVALID_PROMPT_ARGUMENT",
                    {"argument": arg_name},
                )
        if name == "tubitak-2209a-check" and arg_name == "call_year":
            if not _CALL_YEAR_RE.match(cleaned):
                return None, (
                    "Prompt argument 'call_year' must be a 4-digit year (e.g. '2026').",
                    "INVALID_PROMPT_ARGUMENT",
                    {"argument": arg_name},
                )
        resolved[arg_name] = redact_secrets(cleaned)

    if missing_req:
        return None, (
            f"Missing required argument(s) for prompt {name!r}: {missing_req}.",
            "MISSING_PROMPT_ARGUMENTS",
            {"missingArguments": missing_req},
        )

    if name == "prisma-triage":
        prio_flag = " --prioritize" if resolved["prioritize"] == "true" else ""
        text = (
            "Execute isolated PRISMA 2020 dual screening via the 'literature-review-run-prisma' "
            "skill and 'prisma-screener' role:\n"
            f"1. Prepare tamper-sealed packet: `ri screen prepare --stage {resolved['stage']} "
            f"--slot {resolved['slot']}{prio_flag} --json`\n"
            "2. Screen items strictly against the rubric without cross-slot leakage and commit via "
            "`ri screen record --input <decisions.json> --json`.\n"
            "3. Escalate any split verdicts to mandatory human tie-break (`ri screen resolve`) "
            "and inspect PABAK/AC1 + stopping telemetry (`ri screen stats --json`)."
        )
    elif name == "audit-claims":
        strict_flag = " --strict" if resolved["strict"] == "true" else ""
        scope = resolved["scope"]
        text = (
            f"Run Layer B claim verification (scope={scope}) using the "
            "'audit-and-review-research' skill:\n"
            f"1. Prepare isolated entailment packet: `ri audit prepare-entailment --json`\n"
            f"2. Record verified verdicts: `ri audit record-entailment --input <verdicts.json>"
            f"{strict_flag} --json`\n"
            "3. Cross-check 4-class citation polarity (`ri audit prepare-citation-context --json`) "
            f"and zero-LLM claim drift (`ri check claim-drift{strict_flag} --json`)."
        )
    elif name == "peer-review":
        ms_path = resolved["manuscript_path"]
        loc = resolved["locale"]
        if loc == "tr":
            text = (
                f"Taslak `{ms_path}` üzerinde 3-Kişilikli Çekişmeli Hakem Değerlendirmesi "
                "(`method-reviewer`) yürütün:\n"
                f"1. Deterministik güvenlik tabanını koşun: `ri check writing {ms_path} --strict "
                "--json`, `ri check stats-integrity --strict --json`, `ri check all --strict "
                "--json`.\n"
                "2. Yöntem hakemi, alan uzmanı ve adli istatistik hakemi perspektiflerinden "
                "bulgu-kanıt uyumu, L1/L2/L3 katman disiplini ve tekrarlanabilirlik raporu üretin."
            )
        else:
            text = (
                f"Execute a 3-Persona Adversarial Peer Review (`method-reviewer`) on "
                f"`{ms_path}`:\n"
                f"1. Run the deterministic Layer 0 safety floor first: `ri check writing {ms_path} "
                "--strict --json`, `ri check stats-integrity --strict --json`, and "
                "`ri check all --strict --json`.\n"
                "2. Audit methodological rigor, L1/L2/L3 evidence tier fidelity, statistical "
                "integrity, and claim-evidence alignment across all three reviewer personas."
            )
    else:  # tubitak-2209a-check
        stage = resolved["stage"]
        year = resolved["call_year"]
        text = (
            f"Run TÜBİTAK 2209-A ({year}, stage={stage}) pre-submission validation:\n"
            f"1. Check active call rules & stage constraints: `ri pack check --stage {stage} "
            "--strict --json`\n"
            "2. Verify all catalog references & retractions (`ri verify catalog --strict --json`), "
            "4-item budget and 100% work-package closure, and brand-ban compliance.\n"
            "3. Export ÜYZ disclosure (`ri export ai-disclosure --format tubitak-uyz --json`) "
            "and run `ri check all --strict --json`."
        )

    return (
        {
            "name": spec["name"],
            "description": spec["description"],
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": redact_secrets(text),
                    },
                }
            ],
        },
        None,
    )


def _list_resource_templates() -> list[dict[str, Any]]:
    """Return MCP 2026-07-28 ``resources/templates/list`` descriptors."""
    return [
        {
            "uriTemplate": WORKSPACE_RESOURCE_TEMPLATE_URI,
            "name": "Research Workspace Section",
            "title": "Workspace Canonical Snapshot",
            "description": (
                "Confined read-only JSON snapshots of canonical workspace state: "
                "status, gates, catalog, claims, or synthesis-graph."
            ),
            "mimeType": WORKSPACE_RESOURCE_MIME,
            "sections": list(WORKSPACE_RESOURCE_SECTIONS),
        }
    ]


def _read_workspace_section_snapshot(ws: Any, section: str) -> dict[str, Any]:
    """Build a strictly redacted JSON snapshot for one ``ri://workspace/{section}`` section."""
    if section == "status":
        config = ws.load_config()
        state = ws.load_state()
        catalog = ws.load_catalog()
        raw_payload: dict[str, Any] = {
            "section": "status",
            "workspace_id": config.workspace_id,
            "title": config.title,
            "locale": config.locale,
            "project_type": config.project_type,
            "active_pack": config.active_pack.model_dump(mode="json"),
            "pack_stage": (
                state.pack_stage.model_dump(mode="json") if state.pack_stage is not None else None
            ),
            "capability_gates": state.capability_gates.as_status_dict(),
            "counters": state.counters.model_dump(mode="json"),
            "live_counts": {
                "catalog_sources": len(catalog.sources),
                "evidence_units": ws.count_evidence(),
                "claims": ws.count_claims(),
                "provenance_events": ws.count_provenance(),
            },
        }
    elif section == "gates":
        config = ws.load_config()
        state = ws.load_state()
        raw_payload = {
            "section": "gates",
            "workspace_id": config.workspace_id,
            "capability_gates": state.capability_gates.as_status_dict(),
            "gates": state.capability_gates.model_dump(mode="json"),
            "pack_stage": (
                state.pack_stage.model_dump(mode="json") if state.pack_stage is not None else None
            ),
        }
    elif section == "catalog":
        catalog = ws.load_catalog()
        raw_payload = {
            "section": "catalog",
            "count": len(catalog.sources),
            "sources": [src.model_dump(mode="json", by_alias=True) for src in catalog.sources],
        }
    elif section == "claims":
        from research_intel.knowledge.store import load_claims

        claims = load_claims(ws)
        raw_payload = {
            "section": "claims",
            "count": len(claims),
            "claims": [clm.model_dump(mode="json") for clm in claims],
        }
    elif section == "synthesis-graph":
        from research_intel.core.io_utils import read_json

        raw_knowledge_dir = ws.knowledge_dir
        if raw_knowledge_dir.is_symlink():
            raise PathEscapeError("Symlinked knowledge directory is forbidden.")
        raw_graph_file = raw_knowledge_dir / "synthesis_graph.json"
        if raw_graph_file.is_symlink():
            raise PathEscapeError("Symlinked knowledge/synthesis_graph.json is forbidden.")
        graph_path = resolve_safe_path(ws.root, Path("knowledge") / "synthesis_graph.json")
        if graph_path.is_file():
            raw_payload = {
                "section": "synthesis-graph",
                "exists": True,
                "graph": read_json(graph_path),
            }
        else:
            raw_payload = {
                "section": "synthesis-graph",
                "exists": False,
                "graph": None,
            }
    else:
        raise ValueError(
            f"Unsupported workspace section {section!r}; expected one of "
            f"{list(WORKSPACE_RESOURCE_SECTIONS)}."
        )

    cleaned: dict[str, Any] = redact_recursive(sanitize_json_value(raw_payload))
    return cleaned


def _build_server_capabilities() -> dict[str, Any]:
    """Build MCP 2026-07-28 capabilities: Tools, Resources, Prompts, UI, Skills, and Tasks."""
    return {
        "tools": {"listChanged": False},
        "resources": {"subscribe": False, "listChanged": False},
        "prompts": {"listChanged": False},
        "elicitation": {"form": True, "url": False},
        "extensions": {
            MCP_UI_EXTENSION_ID: {
                "mimeTypes": [DEFAULT_UI_RESOURCE_MIME],
            },
            MCP_SKILLS_EXTENSION_ID: {
                "listChanged": False,
                "uriSchemes": ["skill"],
                "methods": ["skills/list", "skills/get"],
            },
            MCP_TASKS_EXTENSION_ID: {
                "listChanged": False,
                "methods": ["tasks/list", "tasks/get", "tasks/cancel"],
            },
        },
    }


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
        http_provider: Callable[[Path], AcademicHttpClient] | None = None,
        rw_index_provider: Callable[[Path], RetractionWatchIndex | None] | None = None,
        skills_root: Path | str | None = None,
    ) -> None:
        cleaned_scope = str(cache_scope).strip()
        if cleaned_scope not in VALID_CACHE_SCOPES:
            raise ValueError(
                f"Invalid MCP cache_scope {cache_scope!r}; "
                f"expected one of {sorted(VALID_CACHE_SCOPES)} (SEP-2549)."
            )
        self.allowed_workspace_root: Path = Path(allowed_workspace_root).resolve()
        self.discover_ttl_ms: int = int(discover_ttl_ms)
        self.cache_scope: str = cleaned_scope
        self._http = http
        self._rw_index = rw_index
        self._http_provider = http_provider
        self._rw_index_provider = rw_index_provider
        self._skills_root: Path | None = (
            Path(skills_root) if skills_root is not None else None
        )
        self._tool_defs_by_name: dict[str, dict[str, Any]] = {
            t["name"]: t for t in get_tool_definitions()
        }

    def list_tools(self) -> list[dict[str, Any]]:
        """Return the 5 coarse-grained MCP tool descriptors."""
        return get_tool_definitions()

    def list_prompts(self) -> list[dict[str, Any]]:
        """Return the 4 native MCP prompt templates."""
        return _list_prompt_descriptors()

    def list_resource_templates(self) -> list[dict[str, Any]]:
        """Return MCP URI resource templates (``ri://workspace/{section}``)."""
        return _list_resource_templates()

    def list_skills(self) -> list[dict[str, Any]]:
        """Return all canonical flat SEP-2640 skill descriptors."""
        return _discover_canonical_skills(
            self._skills_root,
            cache_scope=self.cache_scope,
            ttl_ms=self.discover_ttl_ms,
        )

    def list_resources(self) -> list[dict[str, Any]]:
        """Return MCP Apps UI resources plus SEP-2640 ``skill://<name>`` resource descriptors."""
        resources = list(_load_ui_resources_lazy())
        for skill in self.list_skills():
            resources.append(
                {
                    "uri": skill["uri"],
                    "name": skill["name"],
                    "description": skill["description"],
                    "mimeType": SKILL_RESOURCE_MIME,
                }
            )
        return resources

    def build_discover_payload(self, request_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """Build the mandatory MCP 2026-07-28 ``server/discover`` response object."""
        return {
            "resultType": RESULT_TYPE_COMPLETE,
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "serverInfo": {
                "name": "research-intel",
                "version": __version__,
                "title": "Research Intelligence Kit MCP Server",
            },
            "ttlMs": self.discover_ttl_ms,
            "cacheScope": self.cache_scope,
            "capabilities": _build_server_capabilities(),
            "tools": self.list_tools(),
            "prompts": self.list_prompts(),
            "resources": self.list_resources(),
            "resourceTemplates": self.list_resource_templates(),
            "skills": self.list_skills(),
            "_meta": _build_response_meta(request_meta or {}),
        }

    def handle_raw(self, raw_payload: str | bytes) -> dict[str, Any] | None:
        """Parse and dispatch a raw UTF-8 JSON-RPC 2.0 payload."""
        if isinstance(raw_payload, (bytes, bytearray)):
            try:
                text = raw_payload.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                return jsonrpc_error(None, PARSE_ERROR, f"Invalid UTF-8 payload: {exc.reason}")
        elif isinstance(raw_payload, str):
            text = raw_payload
        else:
            return jsonrpc_error(None, PARSE_ERROR, "Raw payload must be UTF-8 bytes or string.")

        if exceeds_json_depth(text):
            return jsonrpc_error(None, PARSE_ERROR, "Parse error: JSON nesting depth exceeded.")

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            return jsonrpc_error(None, PARSE_ERROR, f"Parse error: {exc.msg}")
        except RecursionError:
            return jsonrpc_error(None, PARSE_ERROR, "Parse error: JSON nesting depth exceeded.")
        return self.handle_request(parsed)

    def handle_request(self, request: Any) -> dict[str, Any] | None:
        """Statelessly dispatch a JSON-RPC 2.0 request object (no handshake required)."""
        if not isinstance(request, dict):
            return jsonrpc_error(None, INVALID_REQUEST, "JSON-RPC request must be a JSON object.")

        has_id = "id" in request
        req_id = request.get("id")

        if has_id and not _is_valid_jsonrpc_id(req_id):
            return jsonrpc_error(
                None,
                INVALID_REQUEST,
                "JSON-RPC 'id' must be a string, finite number, or null (boolean is forbidden).",
            )

        if request.get("jsonrpc") != JSONRPC_VERSION:
            return jsonrpc_error(
                req_id if has_id else None,
                INVALID_REQUEST,
                f"Invalid JSON-RPC version {request.get('jsonrpc')!r}; expected '2.0'.",
            )

        method = request.get("method")
        if not isinstance(method, str) or not method.strip():
            return jsonrpc_error(
                req_id if has_id else None,
                INVALID_REQUEST,
                "JSON-RPC request requires a non-empty string 'method'.",
            )

        # JSON-RPC 2.0 Section 4.1: any request lacking 'id' is a Notification (no reply)
        if not has_id:
            return None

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

        request_meta = _extract_request_meta(request, params)
        response_meta = _build_response_meta(request_meta)

        if method == "ping":
            return jsonrpc_result(
                req_id,
                {"resultType": RESULT_TYPE_COMPLETE, "ok": True, "_meta": response_meta},
            )

        if method == "server/discover":
            return jsonrpc_result(req_id, self.build_discover_payload(request_meta))

        if method == "initialize":
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "serverInfo": {
                        "name": "research-intel",
                        "version": __version__,
                        "title": "Research Intelligence Kit MCP Server",
                    },
                    "capabilities": _build_server_capabilities(),
                    "stateless": True,
                    "_meta": response_meta,
                },
            )

        if method == "tools/list":
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "tools": self.list_tools(),
                    "ttlMs": self.discover_ttl_ms,
                    "cacheScope": self.cache_scope,
                    "_meta": response_meta,
                },
            )

        if method == "tools/call":
            return self._handle_tools_call(req_id, params, response_meta)

        if method == "resources/list":
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "resources": self.list_resources(),
                    "ttlMs": self.discover_ttl_ms,
                    "cacheScope": self.cache_scope,
                    "_meta": response_meta,
                },
            )

        if method == "resources/templates/list":
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "resourceTemplates": self.list_resource_templates(),
                    "ttlMs": self.discover_ttl_ms,
                    "cacheScope": self.cache_scope,
                    "_meta": response_meta,
                },
            )

        if method == "resources/read":
            return self._handle_resources_read(req_id, params, response_meta)

        if method == "prompts/list":
            return self._handle_prompts_list(req_id, params, response_meta)

        if method == "prompts/get":
            return self._handle_prompts_get(req_id, params, response_meta)

        if method == "skills/list":
            return self._handle_skills_list(req_id, params, response_meta)

        if method == "skills/get":
            return self._handle_skills_get(req_id, params, response_meta)

        if method == "tasks/list":
            return self._handle_tasks_list(req_id, params, response_meta)

        if method == "tasks/get":
            return self._handle_tasks_get(req_id, params, response_meta)

        if method == "tasks/cancel":
            return self._handle_tasks_cancel(req_id, params, response_meta)

        if method == "elicitation/create":
            return self._handle_elicitation_create(req_id, params, response_meta)

        return jsonrpc_error(
            req_id,
            METHOD_NOT_FOUND,
            f"Method {method!r} is not supported by research-intel MCP {MCP_PROTOCOL_VERSION}.",
        )

    def _handle_prompts_list(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        del params
        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                "prompts": self.list_prompts(),
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
                "_meta": response_meta,
            },
        )

    def _handle_prompts_get(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        raw_name = params.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "prompts/get requires a non-empty string 'name'.",
                data={"code": "INVALID_PROMPT_NAME", "availablePrompts": list(PROMPT_NAMES)},
            )
        rendered, err = _validate_and_render_prompt(raw_name.strip(), params.get("arguments"))
        if err is not None or rendered is None:
            err_msg, err_code, err_data = err or ("Invalid prompt request.", "INVALID_PROMPT", {})
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                err_msg,
                data={"code": err_code, **err_data},
            )
        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                **rendered,
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
                "_meta": response_meta,
            },
        )

    def _handle_skills_list(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        del params
        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                "skills": self.list_skills(),
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
                "_meta": response_meta,
            },
        )

    def _handle_skills_get(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        raw_name = params.get("name")
        include_refs = bool(params.get("includeReferences", False))
        raw_ref = params.get("reference")
        try:
            safe_name = _validate_skill_name(raw_name)
        except ValueError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "INVALID_SKILL_NAME"},
            )

        if raw_ref is not None:
            try:
                safe_ref = _validate_skill_reference_name(raw_ref)
                ref_uri, ref_text = _read_skill_reference(self._skills_root, safe_name, safe_ref)
            except (ValueError, PathEscapeError) as exc:
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    str(exc),
                    data={"code": "INVALID_SKILL_REFERENCE"},
                )
            except FileNotFoundError as exc:
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    str(exc),
                    data={"code": "SKILL_REFERENCE_NOT_FOUND", "name": safe_name},
                )
            except OSError as exc:
                _logger.warning(
                    "MCP skills/get reference read failed: %s", redact_secrets(str(exc))
                )
                return jsonrpc_error(
                    req_id,
                    INTERNAL_ERROR,
                    "Internal server error while reading skill reference.",
                )
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "name": safe_name,
                    "reference": safe_ref,
                    "uri": ref_uri,
                    "mimeType": SKILL_RESOURCE_MIME,
                    "content": ref_text,
                    "ttlMs": self.discover_ttl_ms,
                    "cacheScope": self.cache_scope,
                    "_meta": response_meta,
                },
            )

        try:
            bundle = _read_skill_bundle(
                self._skills_root,
                safe_name,
                include_references=include_refs,
            )
        except (ValueError, PathEscapeError) as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "INVALID_SKILL_NAME"},
            )
        except FileNotFoundError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "SKILL_NOT_FOUND", "name": safe_name},
            )
        except OSError as exc:
            _logger.warning("MCP skills/get read failed: %s", redact_secrets(str(exc)))
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                f"Internal server error while reading skill {safe_name!r}.",
            )

        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                **bundle,
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
                "_meta": response_meta,
            },
        )

    def _handle_tasks_list(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        status_filter = params.get("status")
        if status_filter is not None:
            if not isinstance(status_filter, str) or status_filter not in VALID_MCP_TASK_STATUSES:
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    (
                        f"Invalid task status filter {status_filter!r}; expected one of "
                        f"{sorted(VALID_MCP_TASK_STATUSES)}."
                    ),
                    data={"code": "INVALID_TASK_STATUS"},
                )

        raw_limit = params.get("limit", 50)
        if (
            isinstance(raw_limit, bool)
            or not isinstance(raw_limit, int)
            or not (1 <= raw_limit <= 200)
        ):
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "tasks/list 'limit' must be an integer between 1 and 200.",
                data={"code": "INVALID_TASK_LIMIT"},
            )

        ws_arg = params.get("workspace_root")
        try:
            ws = open_confined_workspace(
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
        except FileNotFoundError:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "Workspace not found within allowed_workspace_root for tasks/list.",
                data={"code": "WORKSPACE_NOT_FOUND"},
            )

        from research_intel.batch.runner import list_batch_runs

        runs = list_batch_runs(ws)
        tasks = [_batch_run_to_mcp_task(run) for run in runs]
        if status_filter is not None:
            tasks = [t for t in tasks if t["status"] == status_filter]
        tasks = tasks[:raw_limit]

        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                "tasks": tasks,
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
                "_meta": response_meta,
            },
        )

    def _handle_tasks_get(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        raw_task_id = params.get("taskId")
        if not isinstance(raw_task_id, str) or not raw_task_id.strip():
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "tasks/get requires a non-empty string 'taskId'.",
                data={"code": "INVALID_TASK_ID"},
            )

        from research_intel.batch.runner import (
            BatchRunnerError,
            BatchRunNotFoundError,
            InvalidRunIdError,
            load_batch_run,
            validate_run_id,
        )

        try:
            safe_run_id = validate_run_id(raw_task_id)
        except (InvalidRunIdError, ValueError) as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "INVALID_TASK_ID"},
            )

        ws_arg = params.get("workspace_root")
        try:
            ws = open_confined_workspace(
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
        except FileNotFoundError:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "Workspace not found within allowed_workspace_root for tasks/get.",
                data={"code": "WORKSPACE_NOT_FOUND"},
            )

        try:
            run = load_batch_run(ws, safe_run_id)
        except BatchRunNotFoundError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "TASK_NOT_FOUND", "taskId": safe_run_id},
            )
        except (InvalidRunIdError, PathEscapeError, ValueError) as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "INVALID_TASK_ID"},
            )
        except BatchRunnerError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": exc.code},
            )
        except OSError as exc:
            _logger.warning("MCP tasks/get read failed: %s", redact_secrets(str(exc)))
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                f"Internal server error while loading task {safe_run_id!r}.",
            )

        task_obj = _batch_run_to_mcp_task(run)
        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                **task_obj,
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
                "_meta": response_meta,
            },
        )

    def _handle_tasks_cancel(
        self,
        req_id: Any,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Cancel an active batch run cleanly while preserving ``BatchRunStatus`` compatibility."""
        raw_task_id = params.get("taskId")
        if not isinstance(raw_task_id, str) or not raw_task_id.strip():
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "tasks/cancel requires a non-empty string 'taskId'.",
                data={"code": "INVALID_TASK_ID"},
            )

        raw_reason = params.get("reason")
        clean_reason: str | None = None
        if raw_reason is not None:
            if not isinstance(raw_reason, str):
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    "tasks/cancel 'reason' must be a string when provided.",
                    data={"code": "INVALID_CANCEL_REASON"},
                )
            stripped_reason = redact_secrets(raw_reason.strip()[:240])
            clean_reason = stripped_reason or None

        from research_intel.batch.runner import (
            BatchRunnerError,
            BatchRunNotFoundError,
            InvalidRunIdError,
            _save_checkpoint,
            load_batch_run,
            validate_run_id,
        )
        from research_intel.schemas.common import ExitCode, utc_now_iso

        try:
            safe_run_id = validate_run_id(raw_task_id)
        except (InvalidRunIdError, ValueError) as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "INVALID_TASK_ID"},
            )

        ws_arg = params.get("workspace_root")
        try:
            ws = open_confined_workspace(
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
        except FileNotFoundError:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "Workspace not found within allowed_workspace_root for tasks/cancel.",
                data={"code": "WORKSPACE_NOT_FOUND"},
            )

        try:
            run = load_batch_run(ws, safe_run_id)
        except BatchRunNotFoundError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "TASK_NOT_FOUND", "taskId": safe_run_id},
            )
        except (InvalidRunIdError, PathEscapeError, ValueError) as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "INVALID_TASK_ID"},
            )
        except BatchRunnerError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": exc.code},
            )
        except OSError as exc:
            _logger.warning("MCP tasks/cancel read failed: %s", redact_secrets(str(exc)))
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                f"Internal server error while loading task {safe_run_id!r}.",
            )

        current_task = _batch_run_to_mcp_task(run)
        if current_task["status"] == "cancelled":
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "cancelled": True,
                    "alreadyTerminal": True,
                    **current_task,
                    "ttlMs": self.discover_ttl_ms,
                    "cacheScope": self.cache_scope,
                    "_meta": response_meta,
                },
            )

        if run.status in {"passed", "failed"}:
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "cancelled": False,
                    "alreadyTerminal": True,
                    "message": (
                        f"Task {safe_run_id!r} is already in terminal state "
                        f"{current_task['status']!r} and cannot be cancelled."
                    ),
                    **current_task,
                    "ttlMs": self.discover_ttl_ms,
                    "cacheScope": self.cache_scope,
                    "_meta": response_meta,
                },
            )

        cancel_note = clean_reason or "Cancelled via MCP tasks/cancel."
        marked_any = False
        for step in run.steps:
            if step.status == "pending":
                step.status = "skipped"
                step.error = cancel_note
                step.summary["cancelled_by_mcp"] = True
                if clean_reason:
                    step.summary["cancel_reason"] = clean_reason
                marked_any = True
        if not marked_any and run.steps:
            run.steps[-1].summary["cancelled_by_mcp"] = True
            if clean_reason:
                run.steps[-1].summary["cancel_reason"] = clean_reason

        # Persist using valid BatchRunStatus ('failed') + cancelled_by_mcp step marker
        run.status = "failed"
        run.finished_at = utc_now_iso()
        run.exit_code = int(ExitCode.ERROR)
        try:
            _save_checkpoint(ws, run)
        except OSError as exc:
            _logger.warning("MCP tasks/cancel save failed: %s", redact_secrets(str(exc)))
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                f"Internal server error while saving cancelled task {safe_run_id!r}.",
            )

        task_obj = _batch_run_to_mcp_task(run)
        if not run.steps:
            task_obj["status"] = "cancelled"
            task_obj["error"] = None
        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                "cancelled": True,
                "alreadyTerminal": False,
                **task_obj,
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
                "_meta": response_meta,
            },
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

        input_schema = self._tool_defs_by_name[tool_name]["inputSchema"]
        allowed_props = set(input_schema["properties"].keys())
        unknown_keys = sorted(k for k in arguments if k not in allowed_props)
        if unknown_keys:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                f"Unexpected argument(s) for tool {tool_name!r}: {unknown_keys}.",
                data={"unexpectedArguments": unknown_keys},
            )

        validation_error = _validate_tool_arguments(tool_name, input_schema, arguments)
        if validation_error is not None:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                validation_error,
            )

        try:
            envelope = execute_tool(
                tool_name,
                arguments,
                allowed_workspace_root=self.allowed_workspace_root,
                http=self._http,
                rw_index=self._rw_index,
                http_provider=self._http_provider,
                rw_index_provider=self._rw_index_provider,
            )
        except Exception as exc:  # noqa: BLE001
            _logger.warning(
                "MCP tool %r raised unexpected %s: %s",
                tool_name,
                type(exc).__name__,
                redact_secrets(str(exc)),
            )
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                f"Internal server error while executing tool {tool_name!r}.",
            )

        envelope_dict = sanitize_json_value(envelope.model_dump(mode="json"))
        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                "content": [
                    {
                        "type": "text",
                        "text": dumps_json_strict(envelope_dict),
                    }
                ],
                "structuredContent": envelope_dict,
                "isError": not envelope.ok,
                "_meta": response_meta,
            },
        )

    def _handle_skill_resource_read(
        self,
        req_id: Any,
        uri: str,
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Handle ``resources/read`` for SEP-2640 ``skill://<name>`` (and reference) URIs."""
        remainder = uri[len(SKILL_URI_PREFIX) :]
        if (
            not remainder
            or "?" in remainder
            or "#" in remainder
            or "\\" in remainder
            or ".." in remainder
            or remainder.startswith("/")
            or remainder.endswith("/")
        ):
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                f"Invalid or unsafe skill URI {uri!r}.",
                data={"code": "INVALID_SKILL_URI"},
            )

        segments = remainder.split("/")
        if len(segments) == 1:
            try:
                bundle = _read_skill_bundle(self._skills_root, segments[0])
            except (ValueError, PathEscapeError) as exc:
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    str(exc),
                    data={"code": "INVALID_SKILL_NAME"},
                )
            except FileNotFoundError as exc:
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    str(exc),
                    data={"code": "SKILL_NOT_FOUND"},
                )
            except OSError as exc:
                _logger.warning("MCP skill resource read failed: %s", redact_secrets(str(exc)))
                return jsonrpc_error(
                    req_id,
                    INTERNAL_ERROR,
                    "Internal server error while reading skill resource.",
                )
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "ttlMs": self.discover_ttl_ms,
                    "cacheScope": self.cache_scope,
                    "contents": [
                        {
                            "uri": bundle["uri"],
                            "mimeType": SKILL_RESOURCE_MIME,
                            "text": bundle["content"],
                        }
                    ],
                    "_meta": response_meta,
                },
            )

        if len(segments) == 3 and segments[1] == "references":
            try:
                ref_uri, ref_text = _read_skill_reference(
                    self._skills_root, segments[0], segments[2]
                )
            except (ValueError, PathEscapeError) as exc:
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    str(exc),
                    data={"code": "INVALID_SKILL_URI"},
                )
            except FileNotFoundError as exc:
                return jsonrpc_error(
                    req_id,
                    INVALID_PARAMS,
                    str(exc),
                    data={"code": "SKILL_REFERENCE_NOT_FOUND"},
                )
            except OSError as exc:
                _logger.warning("MCP skill ref resource read failed: %s", redact_secrets(str(exc)))
                return jsonrpc_error(
                    req_id,
                    INTERNAL_ERROR,
                    "Internal server error while reading skill reference resource.",
                )
            return jsonrpc_result(
                req_id,
                {
                    "resultType": RESULT_TYPE_COMPLETE,
                    "ttlMs": self.discover_ttl_ms,
                    "cacheScope": self.cache_scope,
                    "contents": [
                        {
                            "uri": ref_uri,
                            "mimeType": SKILL_RESOURCE_MIME,
                            "text": ref_text,
                        }
                    ],
                    "_meta": response_meta,
                },
            )

        return jsonrpc_error(
            req_id,
            INVALID_PARAMS,
            f"Unsupported skill resource URI {uri!r}; expected 'skill://<name>'.",
            data={"code": "INVALID_SKILL_URI"},
        )

    def _handle_workspace_resource_read(
        self,
        req_id: Any,
        uri: str,
        params: dict[str, Any],
        response_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Handle ``resources/read`` for confined ``ri://workspace/{section}`` JSON snapshots."""
        remainder = uri[len(WORKSPACE_URI_PREFIX) :]
        if (
            not remainder
            or "?" in remainder
            or "#" in remainder
            or "\\" in remainder
            or "/" in remainder
            or ".." in remainder
            or "\x00" in remainder
            or remainder not in WORKSPACE_RESOURCE_SECTIONS
        ):
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                (
                    f"Invalid or unsupported workspace resource URI {uri!r}; expected "
                    f"'ri://workspace/{{section}}' with section in "
                    f"{list(WORKSPACE_RESOURCE_SECTIONS)}."
                ),
                data={
                    "code": "INVALID_WORKSPACE_RESOURCE_URI",
                    "supportedSections": list(WORKSPACE_RESOURCE_SECTIONS),
                },
            )

        ws_arg = params.get("workspace_root")
        try:
            ws = open_confined_workspace(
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
        except FileNotFoundError:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "Workspace not found within allowed_workspace_root for workspace resource.",
                data={"code": "WORKSPACE_NOT_FOUND"},
            )

        try:
            snapshot = _read_workspace_section_snapshot(ws, remainder)
        except PathEscapeError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "WORKSPACE_BOUNDARY_VIOLATION"},
            )
        except (FileNotFoundError, ValueError) as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                redact_secrets(str(exc)),
                data={"code": "WORKSPACE_RESOURCE_READ_ERROR", "section": remainder},
            )
        except Exception as exc:  # noqa: BLE001
            _logger.warning(
                "MCP workspace resource %r read failed (%s): %s",
                remainder,
                type(exc).__name__,
                redact_secrets(str(exc)),
            )
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                f"Internal server error while reading workspace section {remainder!r}.",
            )

        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
                "contents": [
                    {
                        "uri": f"{WORKSPACE_URI_PREFIX}{remainder}",
                        "mimeType": WORKSPACE_RESOURCE_MIME,
                        "text": dumps_json_strict(snapshot),
                    }
                ],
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
        if isinstance(uri, str) and uri.startswith(SKILL_URI_PREFIX):
            return self._handle_skill_resource_read(req_id, uri, response_meta)
        if isinstance(uri, str) and uri.startswith(WORKSPACE_URI_PREFIX):
            return self._handle_workspace_resource_read(req_id, uri, params, response_meta)

        expected_uri = _resolve_ui_resource_uri()
        if not isinstance(uri, str) or uri != expected_uri:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                (
                    f"Unknown resource URI {uri!r}; supported URIs are {expected_uri!r}, "
                    "'skill://<name>', and 'ri://workspace/{section}'."
                ),
                data={
                    "supportedUris": [
                        expected_uri,
                        f"{SKILL_URI_PREFIX}<name>",
                        WORKSPACE_RESOURCE_TEMPLATE_URI,
                    ]
                },
            )

        ws_arg = params.get("workspace_root")
        try:
            ws = open_confined_workspace(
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
        except FileNotFoundError:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "Workspace not found within allowed_workspace_root for UI resource.",
                data={"code": "WORKSPACE_NOT_FOUND"},
            )

        try:
            html_content = _render_ui_resource_html_lazy(
                ws.root,
                allowed_workspace_root=self.allowed_workspace_root,
            )
        except WorkspaceBoundaryError as exc:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                str(exc),
                data={"code": "WORKSPACE_BOUNDARY_VIOLATION"},
            )
        except FileNotFoundError:
            return jsonrpc_error(
                req_id,
                INVALID_PARAMS,
                "Workspace not found within allowed_workspace_root for UI resource.",
                data={"code": "WORKSPACE_NOT_FOUND"},
            )
        except Exception as exc:  # noqa: BLE001
            _logger.warning(
                "MCP UI resource render failed (%s): %s",
                type(exc).__name__,
                redact_secrets(str(exc)),
            )
            return jsonrpc_error(
                req_id,
                INTERNAL_ERROR,
                "Internal server error while rendering MCP Apps UI resource.",
            )

        return jsonrpc_result(
            req_id,
            {
                "resultType": RESULT_TYPE_COMPLETE,
                "ttlMs": self.discover_ttl_ms,
                "cacheScope": self.cache_scope,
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

        action = str(params.get("action") or "workspace_operation")
        requested_schema = params.get("requestedSchema")
        if requested_schema is None:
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

        mrtr = build_mrtr_input_required(
            action,
            payload["message"],
            fields=payload["requestedSchema"]["properties"],
            required=payload["requestedSchema"]["required"],
            title=payload["requestedSchema"].get("title"),
        )
        return jsonrpc_result(
            req_id,
            {
                "status": "pending_client_confirmation",
                **payload,
                **mrtr,
                "_meta": response_meta,
            },
        )


__all__ = [
    "DEFAULT_CACHE_SCOPE",
    "DEFAULT_DISCOVER_TTL_MS",
    "DEFAULT_UI_RESOURCE_MIME",
    "DEFAULT_UI_RESOURCE_URI",
    "DEPRECATED_METHODS",
    "HEADER_MISMATCH_ERROR",
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "JSONRPC_VERSION",
    "MAX_CLIENT_CAPABILITIES_BYTES",
    "MAX_JSON_NESTING_DEPTH",
    "MCP_PROTOCOL_VERSION",
    "MCP_SKILLS_EXTENSION_ID",
    "MCP_TASKS_EXTENSION_ID",
    "MCP_UI_EXTENSION_ID",
    "META_CLIENT_CAPABILITIES_KEY",
    "META_CLIENT_INFO_KEY",
    "META_PROGRESS_TOKEN_KEY",
    "META_PROTOCOL_VERSION_KEY",
    "META_REQUEST_ID_KEY",
    "METHOD_NOT_FOUND",
    "McpProtocolDispatcher",
    "PARSE_ERROR",
    "PROMPT_NAMES",
    "RESULT_TYPE_COMPLETE",
    "RESULT_TYPE_INPUT_REQUIRED",
    "SKILL_RESOURCE_MIME",
    "SKILL_URI_PREFIX",
    "UNSUPPORTED_PROTOCOL_VERSION_ERROR",
    "VALID_CACHE_SCOPES",
    "VALID_MCP_TASK_STATUSES",
    "WORKSPACE_RESOURCE_MIME",
    "WORKSPACE_RESOURCE_SECTIONS",
    "WORKSPACE_RESOURCE_TEMPLATE_URI",
    "WORKSPACE_URI_PREFIX",
    "build_confirmation_elicitation",
    "build_form_elicitation",
    "build_mrtr_input_required",
    "decode_mrtr_request_state",
    "dumps_json_strict",
    "encode_mrtr_request_state",
    "exceeds_json_depth",
    "jsonrpc_error",
    "jsonrpc_result",
    "redact_recursive",
]
