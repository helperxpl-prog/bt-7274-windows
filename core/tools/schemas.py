"""
core/tools/schemas.py — Canonical JSON Tool Schemas, Gemini & OpenAI Converters,
and Strict Pure-Python Argument Validation.

Uses zero extra runtime dependencies so PyInstaller bundles stay minimal.
"""
from __future__ import annotations

import copy
import re
from typing import Any, Optional

from core.ai_router import to_openai_tools as _router_to_openai_tools

_SKETCH_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "arduino_list_boards": {
        "name": "arduino_list_boards",
        "description": "List connected Arduino/microcontroller boards and serial ports via `arduino-cli board list --format json`.",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
    "arduino_compile_and_upload": {
        "name": "arduino_compile_and_upload",
        "description": (
            "Write an Arduino sketch into a sanitized subfolder `<sketches_root>/<sketch_name>/<sketch_name>.ino`, "
            "compile it with `arduino-cli`, and optionally upload when `upload=true` and valid `fqbn` + `port` are provided."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "sketch_name": {
                    "type": "string",
                    "description": "Sanitized identifier starting with a letter (letters, digits, '_', '-', max 64 chars). No paths.",
                },
                "code": {
                    "type": "string",
                    "description": "Full Arduino `.ino` source code.",
                },
                "fqbn": {
                    "type": ["string", "null"],
                    "description": "Fully Qualified Board Name (e.g. 'arduino:avr:uno'). Required when uploading.",
                },
                "port": {
                    "type": ["string", "null"],
                    "description": "Serial port (e.g. 'COM3' or '/dev/ttyACM0'). Required when uploading.",
                },
                "upload": {
                    "type": "boolean",
                    "description": "Set true only to upload after a clean compile.",
                    "default": False,
                },
            },
            "required": ["sketch_name", "code"],
            "additionalProperties": False,
        },
    },
    "capture_active_screen": {
        "name": "capture_active_screen",
        "description": "Capture the active window (excluding BT-7274 itself) in memory with optional clipboard context.",
        "parameters": {
            "type": "object",
            "properties": {
                "include_clipboard": {
                    "type": "boolean",
                    "description": "Include current clipboard text in the returned ScreenContext.",
                    "default": True,
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    "get_system_thermals": {
        "name": "get_system_thermals",
        "description": "Query NVIDIA GPU temperature/VRAM/utilization (via nvidia-smi) and Linux CPU package temperature (k10temp/Tctl).",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
    "run_gaming_mode": {
        "name": "run_gaming_mode",
        "description": "Scan and optionally terminate safe idle background RAM hogs using a strict allowlist + never-kill denylist.",
        "parameters": {
            "type": "object",
            "properties": {
                "dry_run": {
                    "type": "boolean",
                    "description": "When true (default), preview candidate processes and RAM savings without killing anything.",
                    "default": True,
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    "undo_last_action": {
        "name": "undo_last_action",
        "description": "Roll back the most recent reversible action recorded in BT-7274's Undo Ledger (file/sketch/config/Gaming Mode).",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
    "toggle_cpu_boost": {
        "name": "toggle_cpu_boost",
        "description": "Query or toggle CPU Boost / Turbo mode (Linux sysfs cpufreq/boost or intel_pstate/no_turbo; Windows powercfg PERFBOOSTMODE).",
        "parameters": {
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "description": "Desired CPU Boost action: 'on', 'off', 'toggle', or 'status'.",
                    "enum": ["on", "off", "toggle", "status"],
                    "default": "toggle",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    "list_available_skills": {
        "name": "list_available_skills",
        "description": "List discovered BT-7274 skills with compact name, description, source, and status.",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
    "load_skill": {
        "name": "load_skill",
        "description": "Dynamically load a skill's full Markdown instructions and unlock its allowed_tools mid-turn.",
        "parameters": {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "Canonical snake_case skill identifier (e.g. 'arduino_builder', 'study_tutor').",
                },
            },
            "required": ["skill_name"],
            "additionalProperties": False,
        },
    },
    "create_skill": {
        "name": "create_skill",
        "description": "Create and validate a new user SKILL.md in the writable user skills directory, record an Undo Ledger entry, and hot-reload the registry.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Unique skill slug matching ^[a-z0-9_]{2,48}$.",
                },
                "display_name": {
                    "type": "string",
                    "description": "Human-readable skill title.",
                },
                "description": {
                    "type": "string",
                    "description": "Short 1-line description used in the idle catalog.",
                },
                "triggers": {
                    "type": "array",
                    "description": "Trigger phrases that auto-activate the skill.",
                    "items": {"type": "string"},
                },
                "instructions": {
                    "type": "string",
                    "description": "Markdown instruction body (capped by max_prompt_chars).",
                },
                "allowed_tools": {
                    "type": "array",
                    "description": "Optional list of canonical BT-7274 tool names unlocked by this skill.",
                    "items": {"type": "string"},
                    "default": [],
                },
                "platforms": {
                    "type": "array",
                    "description": "Supported platforms (e.g. ['win32', 'linux']).",
                    "items": {"type": "string"},
                    "default": ["win32", "linux"],
                },
            },
            "required": ["name", "display_name", "description", "triggers", "instructions"],
            "additionalProperties": False,
        },
    },
}


def get_tool_schema(tool_name: str) -> Optional[dict[str, Any]]:
    schema = TOOL_SCHEMAS.get((tool_name or "").strip())
    return copy.deepcopy(schema) if schema else None


def sanitize_sketch_name(raw_name: str) -> tuple[bool, str, str]:
    """Validate and sanitize an Arduino sketch name (rejects path traversal)."""
    name = (raw_name or "").strip()
    if not name:
        return False, "", "sketch_name must be a non-empty string."
    if any(tok in name for tok in ("/", "\\", "..", "\x00", ":")):
        return False, "", f"sketch_name '{name}' contains forbidden path characters."
    if name.endswith(".ino"):
        name = name[:-4]
    if not _SKETCH_NAME_RE.match(name):
        return (
            False,
            "",
            f"sketch_name '{name}' is invalid (must start with a letter and contain only A-Z, a-z, 0-9, '_', '-', max 64 chars).",
        )
    return True, name, ""


def _gemini_schema_node(node: Any) -> Any:
    """Convert canonical JSON Schema node into Gemini function-declaration format."""
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k == "additionalProperties":
            continue
        if k == "type":
            if isinstance(v, list):
                non_null = [t for t in v if t != "null"]
                if non_null:
                    out["type"] = str(non_null[0]).upper()
                if "null" in v:
                    out["nullable"] = True
            elif isinstance(v, str):
                out["type"] = v.upper()
        elif k == "properties" and isinstance(v, dict):
            out["properties"] = {pk: _gemini_schema_node(pv) for pk, pv in v.items()}
        elif k == "items":
            out["items"] = _gemini_schema_node(v)
        elif k == "required" and isinstance(v, list):
            if v:
                out["required"] = list(v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def to_gemini_function_declarations(names: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """Return tool declarations formatted for Gemini 3 Flash `function_declarations`."""
    selected = names if names is not None else list(TOOL_SCHEMAS.keys())
    decls: list[dict[str, Any]] = []
    for name in selected:
        schema = TOOL_SCHEMAS.get(name)
        if not schema:
            continue
        decls.append(
            {
                "name": schema["name"],
                "description": schema["description"],
                "parameters": _gemini_schema_node(schema["parameters"]),
            }
        )
    return decls


def to_openai_tools(names: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """Return tool definitions formatted for OpenAI-compatible & Ollama `/api/chat`."""
    selected = names if names is not None else list(TOOL_SCHEMAS.keys())
    raw_list: list[dict[str, Any]] = []
    for name in selected:
        schema = TOOL_SCHEMAS.get(name)
        if not schema:
            continue
        params = copy.deepcopy(schema["parameters"])
        # Normalize nullable union types cleanly while preserving JSON Schema validity
        props = params.get("properties", {})
        for pk, pv in props.items():
            if isinstance(pv, dict) and isinstance(pv.get("type"), list):
                props[pk] = dict(pv)
        raw_list.append(
            {
                "name": schema["name"],
                "description": schema["description"],
                "parameters": params,
            }
        )
    return _router_to_openai_tools(raw_list)


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    return True


def validate_tool_args(tool_name: str, args: Any) -> tuple[bool, dict[str, Any], str]:
    """Validate LLM-supplied tool arguments against the canonical JSON Schema.

    Returns `(ok, normalized_args, error_message)`.
    """
    schema = TOOL_SCHEMAS.get((tool_name or "").strip())
    if schema is None:
        return False, {}, f"Unknown tool '{tool_name}'. Available tools: {', '.join(sorted(TOOL_SCHEMAS))}."

    if args is None:
        raw_args: dict[str, Any] = {}
    elif isinstance(args, dict):
        raw_args = dict(args)
    else:
        return False, {}, f"Tool '{tool_name}' arguments must be a JSON object, got {type(args).__name__}."

    params = schema.get("parameters", {})
    properties: dict[str, Any] = params.get("properties", {})
    required: list[str] = list(params.get("required", []))
    allow_extra = bool(params.get("additionalProperties", True))

    if not allow_extra:
        extras = [k for k in raw_args.keys() if k not in properties]
        if extras:
            return (
                False,
                {},
                f"Tool '{tool_name}' received unexpected argument(s): {', '.join(sorted(extras))}.",
            )

    missing = [k for k in required if k not in raw_args or raw_args[k] is None]
    if missing:
        return (
            False,
            {},
            f"Tool '{tool_name}' missing required argument(s): {', '.join(missing)}.",
        )

    normalized: dict[str, Any] = {}
    for prop_name, prop_schema in properties.items():
        if prop_name in raw_args:
            val = raw_args[prop_name]
            expected_type = prop_schema.get("type")
            allowed_types = expected_type if isinstance(expected_type, list) else ([expected_type] if expected_type else [])
            if allowed_types and not any(_matches_type(val, t) for t in allowed_types):
                return (
                    False,
                    {},
                    f"Tool '{tool_name}' argument '{prop_name}' must be of type {'|'.join(allowed_types)}, got {type(val).__name__}.",
                )
            if "enum" in prop_schema and val not in prop_schema["enum"]:
                return (
                    False,
                    {},
                    f"Tool '{tool_name}' argument '{prop_name}' must be one of {prop_schema['enum']}.",
                )
            normalized[prop_name] = val
        elif "default" in prop_schema:
            normalized[prop_name] = copy.deepcopy(prop_schema["default"])

    # Tool-specific semantic validation
    if tool_name == "arduino_compile_and_upload":
        ok_name, clean_name, err_name = sanitize_sketch_name(normalized.get("sketch_name", ""))
        if not ok_name:
            return False, {}, err_name
        normalized["sketch_name"] = clean_name
        code = normalized.get("code", "")
        if not isinstance(code, str) or not code.strip():
            return False, {}, "Tool 'arduino_compile_and_upload' requires non-empty 'code'."
        if normalized.get("upload"):
            if not normalized.get("fqbn"):
                return False, {}, "Tool 'arduino_compile_and_upload' requires 'fqbn' when upload=true."
            if not normalized.get("port"):
                return False, {}, "Tool 'arduino_compile_and_upload' requires 'port' when upload=true."

    return True, normalized, ""


__all__ = [
    "TOOL_SCHEMAS",
    "get_tool_schema",
    "sanitize_sketch_name",
    "to_gemini_function_declarations",
    "to_openai_tools",
    "validate_tool_args",
]
