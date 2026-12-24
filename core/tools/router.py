"""
core/tools/router.py — Typed ToolResult & Safe Tool Dispatcher for BT-7274.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from core.tools.schemas import validate_tool_args

log = logging.getLogger("bt7274.tools.router")


@dataclass
class ToolResult:
    ok: bool
    tool_name: str
    data: dict[str, Any] = field(default_factory=dict)
    stdout: str = ""
    stderr: str = ""
    error_code: Optional[str] = None
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tool_name": self.tool_name,
            "data": dict(self.data),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "error_code": self.error_code,
            "retryable": self.retryable,
        }


ToolHandler = Callable[[dict[str, Any]], ToolResult]


class ToolRouter:
    """Strict validating dispatcher mapping tool_name -> handler."""

    def __init__(self) -> None:
        self._handlers: dict[str, ToolHandler] = {}

    def register(self, tool_name: str, handler: ToolHandler) -> None:
        self._handlers[str(tool_name).strip()] = handler

    def registered_tools(self) -> list[str]:
        return sorted(self._handlers.keys())

    def dispatch(self, tool_name: str, args: Optional[dict[str, Any]] = None) -> ToolResult:
        name = (tool_name or "").strip()
        ok, clean_args, err = validate_tool_args(name, args)
        if not ok:
            return ToolResult(
                ok=False,
                tool_name=name,
                data={"invalid_args": args if isinstance(args, dict) else str(args)},
                stdout="",
                stderr=err,
                error_code="VALIDATION_ERROR",
                retryable=True,
            )

        handler = self._handlers.get(name)
        if handler is None:
            return ToolResult(
                ok=False,
                tool_name=name,
                data={},
                stdout="",
                stderr=f"No handler registered for tool '{name}'.",
                error_code="HANDLER_NOT_FOUND",
                retryable=False,
            )

        try:
            res = handler(clean_args)
            if isinstance(res, ToolResult):
                return res
            return ToolResult(
                ok=True,
                tool_name=name,
                data=res if isinstance(res, dict) else {"result": res},
            )
        except Exception as exc:
            log.exception("Tool '%s' raised an unexpected exception", name)
            return ToolResult(
                ok=False,
                tool_name=name,
                data={},
                stdout="",
                stderr=f"{type(exc).__name__}: {exc}",
                error_code="EXECUTION_EXCEPTION",
                retryable=False,
            )


def build_default_router() -> ToolRouter:
    """Build a ToolRouter wired to BT-7274's standard tool handlers."""
    from core.qol.gaming_mode import get_system_thermals, run_gaming_mode
    from core.tools.arduino_tool import arduino_compile_and_upload, arduino_list_boards
    from core.vision.screen_capture import capture_active_screen

    router = ToolRouter()
    router.register("arduino_list_boards", lambda _args: arduino_list_boards())
    router.register(
        "arduino_compile_and_upload",
        lambda args: arduino_compile_and_upload(
            sketch_name=args["sketch_name"],
            code=args["code"],
            fqbn=args.get("fqbn"),
            port=args.get("port"),
            upload=bool(args.get("upload", False)),
        ),
    )
    router.register(
        "capture_active_screen",
        lambda args: _handle_capture_screen(include_clipboard=bool(args.get("include_clipboard", True))),
    )
    router.register("get_system_thermals", lambda _args: _handle_thermals(get_system_thermals))
    router.register(
        "run_gaming_mode",
        lambda args: _handle_gaming_mode(run_gaming_mode, dry_run=bool(args.get("dry_run", True))),
    )
    router.register("undo_last_action", lambda _args: _handle_undo_last_action())
    router.register(
        "toggle_cpu_boost",
        lambda args: _handle_cpu_boost(str(args.get("state") or "toggle")),
    )
    return router


def _handle_capture_screen(include_clipboard: bool = True) -> ToolResult:
    from core.vision.screen_capture import capture_active_screen

    ctx = capture_active_screen(include_clipboard=include_clipboard)
    return ToolResult(
        ok=True,
        tool_name="capture_active_screen",
        data=ctx.to_dict(),
        stdout=f"Captured screen context via {ctx.source_mode} (window='{ctx.window_title}').",
        stderr="; ".join(ctx.warnings),
        error_code=None,
        retryable=False,
    )


def _handle_thermals(fn: Callable[[], dict[str, Any]]) -> ToolResult:
    report = fn()
    return ToolResult(
        ok=bool(report.get("ok", True)),
        tool_name="get_system_thermals",
        data=report,
        stdout=str(report.get("summary", "")),
        stderr="; ".join(report.get("warnings", [])),
        error_code=report.get("error_code"),
        retryable=False,
    )


def _handle_gaming_mode(fn: Callable[..., dict[str, Any]], dry_run: bool = True) -> ToolResult:
    report = fn(dry_run=dry_run)
    return ToolResult(
        ok=bool(report.get("ok", True)),
        tool_name="run_gaming_mode",
        data=report,
        stdout=str(report.get("summary", "")),
        stderr="; ".join(report.get("errors", [])),
        error_code=report.get("error_code"),
        retryable=False,
    )


def _handle_undo_last_action() -> ToolResult:
    from core.undo.ledger import get_default_ledger

    res = get_default_ledger().undo_last()
    return ToolResult(
        ok=res.ok,
        tool_name="undo_last_action",
        data={
            "entry_id": res.entry_id,
            "action_type": res.action_type,
            "target": res.target,
            "relaunched": list(res.relaunched),
        },
        stdout=res.message,
        stderr="; ".join(res.errors),
        error_code=None if res.ok else "UNDO_FAILED",
        retryable=False,
    )


def _handle_cpu_boost(state: str = "toggle") -> ToolResult:
    from core.qol.cpu_boost import toggle_cpu_boost

    res = toggle_cpu_boost(state)
    return ToolResult(
        ok=bool(res.get("ok")),
        tool_name="toggle_cpu_boost",
        data=res,
        stdout=str(res.get("message") or ""),
        stderr="" if res.get("ok") else str(res.get("message") or ""),
        error_code=None if res.get("ok") else "CPU_BOOST_FAILED",
        retryable=False,
    )


__all__ = ["ToolHandler", "ToolResult", "ToolRouter", "build_default_router"]
