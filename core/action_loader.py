"""
Action discovery, validation, and dispatch — the built-in twin of plugin_loader.

Every actions/*.py that exposes a module-level ``TOOL`` dict is auto-discovered
here, exactly like a drop-in plugin, so main.py never has to hardcode a tool
declaration or a dispatch branch for it. Adding a new bundled action is then the
same one-file operation as writing a plugin: define ``TOOL`` and a handler.

``TOOL`` shape (see actions/open_app.py for a live example):

    TOOL = {
        "name":        "open_app",              # unique, ^[a-zA-Z_][a-zA-Z0-9_]{0,63}$
        "description":  "...",                   # what Gemini reads to route the call
        "parameters":  {"type": "OBJECT", ...}, # Gemini function-declaration schema
        "handler":      open_app,                # the callable to run
    }

The handler is invoked through signature introspection: it receives ``parameters``
plus whichever of ``player`` / ``speak`` / ``response`` / ``session_memory`` it
actually declares — so existing action signatures work unchanged.

Discovery runs once at startup; import errors, validation errors, and name
collisions are logged and the offending file is skipped — they NEVER raise out
of discover_actions() and never abort the scan of the remaining files.
"""
from __future__ import annotations

import importlib.util
import inspect
import re
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_DEFAULT_PARAMS = {"type": "OBJECT", "properties": {}}
_CTX_KEYS = ("player", "speak", "response", "session_memory")


# A tool may declare that the model should NOT be held up waiting for it.
# `behavior` goes to the API with the declaration; `scheduling` decides when the
# eventual result is allowed back into the conversation:
#   WHEN_IDLE  — wait for a gap in the speech (the sane default)
#   SILENT     — record it, do not prompt a reply (the tool already announced)
#   INTERRUPT  — cut in immediately (only when the answer cannot wait)
_BEHAVIORS = ("BLOCKING", "NON_BLOCKING")
_SCHEDULING = ("WHEN_IDLE", "SILENT", "INTERRUPT")


def _opt_upper(value, allowed: tuple[str, ...]) -> Optional[str]:
    v = str(value or "").strip().upper()
    return v if v in allowed else None


def sanitize_tool_schema(node):
    """Ensure nested ARRAY schemas always declare `items` for strict Gemini Live validation."""
    if isinstance(node, dict):
        out = {k: sanitize_tool_schema(v) for k, v in node.items()}
        t = str(out.get("type") or "").upper()
        if t == "ARRAY" and "items" not in out:
            out["items"] = {"type": "STRING"}
        return out
    if isinstance(node, list):
        return [sanitize_tool_schema(v) for v in node]
    return node


@dataclass
class ActionRecord:
    name: str
    description: str = ""
    parameters: dict = field(default_factory=lambda: dict(_DEFAULT_PARAMS))
    handler: Optional[Callable] = None
    file: str = ""
    valid: bool = False
    error: str = ""
    behavior: Optional[str] = None     # None = the API's default (blocking)
    scheduling: Optional[str] = None   # None = the API's default (WHEN_IDLE)


class ActionRegistry:
    def __init__(self, actions: dict[str, ActionRecord], logger: Callable[[str], None]):
        self._actions = actions          # name -> ActionRecord, VALID entries only
        self._all_records: list[ActionRecord] = []
        self._logger = logger

    # -- called by main.py at LiveConnectConfig build time --
    def get_tool_declarations(self) -> list[dict]:
        out = []
        for rec in self._actions.values():
            decl = {"name": rec.name, "description": rec.description,
                    "parameters": rec.parameters}
            if rec.behavior:
                decl["behavior"] = rec.behavior
            out.append(decl)
        return out

    def has(self, name: str) -> bool:
        return name in self._actions

    def scheduling(self, name: str) -> Optional[str]:
        """How this action's result should re-enter the conversation, if it said."""
        rec = self._actions.get(name)
        return rec.scheduling if rec else None

    def names(self) -> set[str]:
        return set(self._actions.keys())

    # -- called by main.py from _execute_tool --
    def run(self, name: str, parameters: dict, ctx: dict | None = None) -> str:
        rec = self._actions.get(name)
        if rec is None or not rec.valid:
            return f"Action '{name}' is not available."
        try:
            return _call_handler(rec.handler, parameters, ctx or {}) or "Done."
        except Exception as e:
            self._logger(f"Action '{name}' crashed during run(): {e}")
            traceback.print_exc()
            return f"Tool '{name}' failed: {e}"


def _call_handler(fn: Callable, parameters: dict, ctx: dict) -> str:
    """Invoke the handler passing only the context kwargs it actually declares
    (or all of them if it has **kwargs), so each action's existing signature
    works unchanged."""
    sig = inspect.signature(fn)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    kwargs = {}
    for key in _CTX_KEYS:
        if has_var_kw or key in sig.parameters:
            kwargs[key] = ctx.get(key)
    return fn(parameters=parameters, **kwargs)


def _validate_tool_dict(tool, fallback_name: str, filename: str) -> ActionRecord:
    """Validate one TOOL specification dict without raising."""
    if not isinstance(tool, dict):
        return ActionRecord(name=fallback_name, file=filename,
                            error="TOOL entry must be a dict.")

    name = tool.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        return ActionRecord(name=str(name or fallback_name), file=filename,
                            error="TOOL['name'] missing or not a valid identifier.")

    description = tool.get("description")
    if not isinstance(description, str) or not description.strip():
        return ActionRecord(name=name, file=filename,
                            error="TOOL['description'] missing or empty.")

    parameters = tool.get("parameters", _DEFAULT_PARAMS)
    if not isinstance(parameters, dict) or parameters.get("type") != "OBJECT":
        return ActionRecord(name=name, file=filename,
                            error="TOOL['parameters'] must be a dict with \"type\": \"OBJECT\".")
    parameters = sanitize_tool_schema(parameters)

    handler = tool.get("handler")
    if not callable(handler):
        return ActionRecord(name=name, file=filename,
                            error="TOOL['handler'] missing or not callable.")

    return ActionRecord(name=name, description=description.strip(), parameters=parameters,
                        handler=handler, file=filename, valid=True, error="",
                        behavior=_opt_upper(tool.get("behavior"), _BEHAVIORS),
                        scheduling=_opt_upper(tool.get("scheduling"), _SCHEDULING))


def _validate(module, filename: str) -> ActionRecord:
    """Returns an ActionRecord; .valid=False + .error set on any problem. Never raises."""
    tool = getattr(module, "TOOL", None)
    if not isinstance(tool, dict):
        return ActionRecord(name=Path(filename).stem, file=filename,
                            error="No module-level TOOL dict (not a discoverable action).")
    return _validate_tool_dict(tool, Path(filename).stem, filename)


def discover_actions(actions_dir: Path, reserved_names: set[str] | None = None,
                     logger: Callable[[str], None] = print) -> ActionRegistry:
    """
    Scans actions_dir for *.py files (skips files starting with '_'). A file is
    only treated as an action if it exposes a module-level TOOL dict; files
    without one (shared helpers, capture-only modules) are silently ignored.
    Import/validation errors and name collisions are logged and the file is
    skipped — they NEVER raise out of this function.
    """
    reserved = reserved_names or set()
    try:
        actions_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    valid: dict[str, ActionRecord] = {}
    all_records: list[ActionRecord] = []

    files = sorted(actions_dir.glob("*.py"), key=lambda p: p.name) if actions_dir.exists() else []
    targets: list[tuple[str, Optional[Path]]] = [
        (f"actions.{p.stem}", p) for p in files if not p.name.startswith("_")
    ]

    # When running as a compiled standalone executable or when actions_dir has no raw .py files,
    # discover bundled actions from the compiled package/runtime.
    if not targets or getattr(sys, "frozen", False):
        try:
            import actions
            import pkgutil
            for _, modname, ispkg in pkgutil.iter_modules(actions.__path__):
                if not ispkg and not modname.startswith("_"):
                    full = f"actions.{modname}"
                    if not any(t[0] == full for t in targets):
                        targets.append((full, None))
        except Exception:
            pass

        known_actions = [
            "background_monitor", "browser_control", "code_helper",
            "computer_control", "computer_settings", "desktop", "dev_agent",
            "file_controller", "file_processor", "flight_finder", "game_updater",
            "open_app", "proactive", "protocol_control", "reminder", "screen_processor",
            "send_message", "system_monitor", "terminal_agent", "weather_report",
            "web_search", "workspace_tools", "youtube_video",
        ]
        for modname in known_actions:
            full = f"actions.{modname}"
            if not any(t[0] == full for t in targets):
                targets.append((full, None))

    for module_name, path in targets:
        stem = module_name.split(".")[-1]
        file_repr = path.name if path else f"{stem}.py"
        try:
            module = sys.modules.get(module_name)
            if module is None:
                if path and path.exists():
                    spec = importlib.util.spec_from_file_location(module_name, path)
                    if spec is None or spec.loader is None:
                        raise ImportError("could not build import spec")
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[module_name] = module
                    try:
                        spec.loader.exec_module(module)
                    except Exception:
                        sys.modules.pop(module_name, None)
                        raise
                else:
                    module = importlib.import_module(module_name)

            raw_tools = getattr(module, "TOOLS", None)
            raw_tool = getattr(module, "TOOL", None)
            if raw_tools is None and raw_tool is None:
                continue   # not an action file — a helper/capture-only module

            specs = list(raw_tools) if isinstance(raw_tools, (list, tuple)) else [raw_tool]
            for idx_s, tspec in enumerate(specs):
                rec = _validate_tool_dict(tspec, f"{stem}_{idx_s}", file_repr)
                if rec.valid and rec.name in reserved:
                    rec = ActionRecord(name=rec.name, file=file_repr,
                                       error=f"Name '{rec.name}' collides with a reserved core tool — rejected.")
                elif rec.valid and rec.name in valid:
                    other = valid[rec.name].file
                    rec = ActionRecord(name=rec.name, file=file_repr,
                                       error=f"Name '{rec.name}' already used by action '{other}' — rejected.")

                all_records.append(rec)
                if rec.valid:
                    valid[rec.name] = rec
                    logger(f"Action loaded: {rec.name} ({file_repr})")
                else:
                    logger(f"Action rejected: {file_repr} — {rec.error}")
            continue

        except Exception as e:
            rec = ActionRecord(name=stem, file=file_repr,
                               error=f"Failed to load: {e}")
            traceback.print_exc()
            all_records.append(rec)
            logger(f"Action rejected: {file_repr} — {rec.error}")

    registry = ActionRegistry(valid, logger)
    registry._all_records = all_records
    logger(f"Action discovery complete: {len(valid)} active.")
    return registry
