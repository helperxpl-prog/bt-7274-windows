"""
actions/terminal_agent.py — Bundled Smart Terminal, Error-Fixing & Live-Typing Tool.

Discovered automatically by `core.action_loader`. Exposes one unified entry point
(`terminal_agent`) supporting:
- diagnose_and_fix: Run read-only system/error diagnostics -> plan fix -> open/focus native
  terminal -> type command character-by-character -> verify (max 3 retries).
- diagnose_only: Run bounded Tier-1 read-only diagnostics and return environment fingerprint + output.
- type_command: Risk-classify an explicit command, back up user configs, focus terminal,
  and live-type char-by-char (never uses clipboard; holds before Enter on Tier 3).
- approve_enter / send_ctrl_c / abort / status: Live execution controls.
"""
from __future__ import annotations

import json
from typing import Optional

from core.env_fingerprint import collect_env_fingerprint, format_env_prompt, pull_error_context
from core.terminal_agent import get_terminal_agent


def terminal_agent(
    parameters: dict,
    player=None,
    speak=None,
    response=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = str(params.get("action") or "").strip().lower()
    command = str(params.get("command") or "").strip()
    goal = str(params.get("goal") or params.get("issue") or params.get("error") or "").strip()
    error_text = str(params.get("error_text") or params.get("error") or "").strip()
    cwd = str(params.get("cwd") or "").strip() or None
    session_mode = str(params.get("session_mode") or "auto").strip().lower()
    preferred = str(params.get("preferred_terminal") or "").strip()
    explanation = str(params.get("explanation") or "").strip()
    rollback_note = str(params.get("rollback_note") or "").strip()
    verify_command = str(params.get("verify_command") or "").strip()
    diag_cmds = params.get("diagnostic_commands")
    if isinstance(diag_cmds, str):
        diag_cmds = [x.strip() for x in diag_cmds.splitlines() if x.strip()]

    agent = get_terminal_agent()

    if not action:
        if command:
            action = "type_command"
        elif goal or error_text:
            action = "diagnose_and_fix"
        else:
            action = "diagnose_only"

    if action in ("abort", "stop", "kill"):
        return agent.abort("AI tool abort call")

    if action in ("ctrl_c", "send_ctrl_c", "interrupt_command"):
        return agent.send_ctrl_c()

    if action in ("approve", "approve_enter", "press_enter"):
        return agent.approve_enter()

    if action == "status":
        snap = agent.snapshot().to_dict()
        fp = collect_env_fingerprint(refresh=False, cwd=cwd)
        return json.dumps({"state": snap, "typing_ready": fp.typing_ready, "typing_backend": fp.typing_backend, "terminals": fp.installed_terminals}, indent=2)

    if action in ("diagnose", "diagnose_only", "fingerprint", "inspect"):
        fp, results = agent.run_diagnostics_only(
            goal=goal or "Inspect system & environment",
            commands=diag_cmds,
            cwd=cwd,
            error_text=error_text,
        )
        err_ctx = pull_error_context(explicit_error=error_text)
        lines = [format_env_prompt(fp, err_ctx), "", "[DIAGNOSTIC OUTPUTS]"]
        for r in results:
            lines.append(f"$ {r.command} (exit={r.exit_code}, {r.duration_ms}ms)")
            if r.stdout.strip():
                lines.append(f"STDOUT:\n{r.stdout.strip()}")
            if r.stderr.strip():
                lines.append(f"STDERR:\n{r.stderr.strip()}")
        return "\n".join(lines)

    if action in ("type", "type_command", "run_command", "live_type"):
        if not command:
            return "Missing `command` parameter for live terminal typing."
        res = agent.type_command_safely(
            command,
            explanation=explanation or f"Running command: {command}",
            rollback_note=rollback_note,
            cwd=cwd,
            session_mode=session_mode,
            preferred_terminal=preferred,
            verify_command=verify_command,
        )
        return json.dumps(res, indent=2)

    if action in ("diagnose_and_fix", "fix", "troubleshoot", "debug"):
        target_goal = goal or error_text or command or "Diagnose and fix reported issue"
        res = agent.diagnose_and_fix(
            target_goal,
            error_text=error_text or goal,
            diagnostic_commands=diag_cmds,
            cwd=cwd,
            session_mode=session_mode,
            preferred_terminal=preferred,
        )
        return json.dumps(res, indent=2)

    return f"Unsupported terminal_agent action '{action}'."


TOOL = {
    "name": "terminal_agent",
    "description": (
        "Cross-platform Smart Terminal, Environment Diagnostic & Live-Typing Agent. "
        "Collects real OS/distro/display/shell/package-manager context, runs SAFE Tier-1 "
        "read-only diagnostic commands in background to capture stdout/stderr/exit_code, "
        "and types fixes character-by-character into the native OS terminal (konsole/Linux, "
        "wt.exe/PowerShell/Windows, Terminal.app/iTerm2/macOS) with ZERO clipboard pollution "
        "and instant double-Esc/HUD abort support. Tier 3 privileged commands never auto-press Enter."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "Operation: diagnose_and_fix (default for errors/fixes), diagnose_only "
                    "(read-only inspection + fingerprint), type_command (live-type explicit command), "
                    "approve_enter, send_ctrl_c, abort, or status."
                ),
            },
            "goal": {
                "type": "STRING",
                "description": "Problem description, task goal, or error message to troubleshoot.",
            },
            "error_text": {
                "type": "STRING",
                "description": "Exact terminal traceback, stderr, or error text if provided.",
            },
            "command": {
                "type": "STRING",
                "description": "Explicit shell command to classify and type character-by-character (for action=type_command).",
            },
            "explanation": {
                "type": "STRING",
                "description": "Concise 1-line plain-English explanation of why the command is run.",
            },
            "rollback_note": {
                "type": "STRING",
                "description": "How to revert changes if the command modifies state or is privileged.",
            },
            "diagnostic_commands": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Optional list of safe read-only Tier 1 inspection commands to run first.",
            },
            "verify_command": {
                "type": "STRING",
                "description": "Optional read-only command to verify success after execution.",
            },
            "cwd": {
                "type": "STRING",
                "description": "Optional working directory path.",
            },
            "session_mode": {
                "type": "STRING",
                "description": "auto (focus existing terminal or launch one), existing, or dedicated (open new BT-7274 terminal).",
            },
            "preferred_terminal": {
                "type": "STRING",
                "description": "Optional terminal binary override (konsole, kitty, wt, powershell, Terminal, etc.).",
            },
        },
        "required": [],
    },
    "handler": terminal_agent,
}
