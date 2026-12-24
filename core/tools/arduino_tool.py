"""
core/tools/arduino_tool.py — Safe `arduino-cli` discovery, board listing,
sketch writing, compiling, uploading, and structured compiler error parsing.

All subprocess invocations strictly use `shell=False` and list arguments.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from core.tools.arduino_sanity import analyze_sketch
from core.tools.router import ToolResult
from core.tools.schemas import sanitize_sketch_name

_DEFAULT_TIMEOUT_S = 60.0
_LIST_TIMEOUT_S = 15.0

_GCC_ERROR_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+):\s*(?P<level>error|fatal error|warning):\s*(?P<msg>.+)$",
    re.MULTILINE,
)

_INVALID_PORT_RE = re.compile(r"^[A-Za-z0-9/\\._:-]+$")
_INVALID_FQBN_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+(:[A-Za-z0-9_=.,-]+)?$")

_MISSING_INSTALL_HINT = (
    "arduino-cli was not found on PATH or standard install locations. "
    "Install it from https://arduino.github.io/arduino-cli/ "
    "(Linux: `sudo pacman -S arduino-cli` or curl script; "
    "Windows: `winget install ArduinoSA.CLI`)."
)


def default_sketches_root() -> Path:
    return Path.home() / "Documents" / "BT7274_Sketches"


def find_arduino_cli() -> Optional[str]:
    """Locate `arduino-cli` on PATH or common Windows/Linux install paths."""
    on_path = shutil.which("arduino-cli")
    if on_path:
        return on_path

    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "Arduino CLI" / "arduino-cli.exe")
            candidates.append(Path(local_app) / "Microsoft" / "WinGet" / "Links" / "arduino-cli.exe")
        candidates.append(Path(prog_files) / "Arduino CLI" / "arduino-cli.exe")
        candidates.append(Path.home() / "scoop" / "shims" / "arduino-cli.exe")
    else:
        candidates.extend(
            [
                Path.home() / ".local" / "bin" / "arduino-cli",
                Path.home() / "bin" / "arduino-cli",
                Path("/usr/local/bin/arduino-cli"),
                Path("/usr/bin/arduino-cli"),
                Path("/opt/arduino-cli/arduino-cli"),
            ]
        )

    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def parse_compiler_errors(stderr: str, stdout: str = "") -> list[dict[str, Any]]:
    """Parse GCC / arduino-cli diagnostics into structured error entries."""
    combined = "\n".join(part for part in (stderr, stdout) if part)
    parsed: list[dict[str, Any]] = []
    for match in _GCC_ERROR_RE.finditer(combined):
        parsed.append(
            {
                "file": match.group("file").strip(),
                "line": int(match.group("line")),
                "column": int(match.group("col")),
                "level": match.group("level").strip(),
                "message": match.group("msg").strip(),
            }
        )
    return parsed


def _run_cli(cmd: list[str], timeout: float) -> tuple[Optional[subprocess.CompletedProcess[str]], Optional[str]]:
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc, None
    except FileNotFoundError:
        return None, "ARDUINO_CLI_MISSING"
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT"
    except Exception as exc:
        return None, f"SUBPROCESS_ERROR:{exc}"


def arduino_list_boards(cli_path: Optional[str] = None) -> ToolResult:
    """List connected Arduino boards and serial ports in JSON format."""
    cli = cli_path or find_arduino_cli()
    if not cli:
        return ToolResult(
            ok=False,
            tool_name="arduino_list_boards",
            data={"install_hint": _MISSING_INSTALL_HINT},
            stdout="",
            stderr=_MISSING_INSTALL_HINT,
            error_code="ARDUINO_CLI_MISSING",
            retryable=False,
        )

    proc, err = _run_cli([cli, "board", "list", "--format", "json"], timeout=_LIST_TIMEOUT_S)
    if err == "ARDUINO_CLI_MISSING":
        return ToolResult(
            ok=False,
            tool_name="arduino_list_boards",
            data={"install_hint": _MISSING_INSTALL_HINT},
            stderr=_MISSING_INSTALL_HINT,
            error_code="ARDUINO_CLI_MISSING",
            retryable=False,
        )
    if err or proc is None:
        return ToolResult(
            ok=False,
            tool_name="arduino_list_boards",
            stderr=f"arduino-cli board list failed: {err}",
            error_code="TIMEOUT" if err == "TIMEOUT" else "CLI_ERROR",
            retryable=(err == "TIMEOUT"),
        )

    if proc.returncode != 0:
        return ToolResult(
            ok=False,
            tool_name="arduino_list_boards",
            stdout=proc.stdout or "",
            stderr=proc.stderr or f"arduino-cli exited with code {proc.returncode}",
            error_code="CLI_EXIT_ERROR",
            retryable=False,
        )

    boards: list[dict[str, Any]] = []
    try:
        payload = json.loads(proc.stdout or "{}")
        raw_ports = payload.get("detected_ports", payload) if isinstance(payload, dict) else payload
        if isinstance(raw_ports, list):
            for entry in raw_ports:
                if not isinstance(entry, dict):
                    continue
                port_info = entry.get("port") or {}
                matching = entry.get("matching_boards") or []
                fqbns = [b.get("fqbn") for b in matching if isinstance(b, dict) and b.get("fqbn")]
                names = [b.get("name") for b in matching if isinstance(b, dict) and b.get("name")]
                boards.append(
                    {
                        "port": port_info.get("address", ""),
                        "protocol": port_info.get("protocol", ""),
                        "fqbns": fqbns,
                        "names": names,
                    }
                )
    except json.JSONDecodeError:
        return ToolResult(
            ok=False,
            tool_name="arduino_list_boards",
            stdout=proc.stdout or "",
            stderr="Failed to parse JSON output from `arduino-cli board list --format json`.",
            error_code="JSON_PARSE_ERROR",
            retryable=False,
        )

    return ToolResult(
        ok=True,
        tool_name="arduino_list_boards",
        data={"boards": boards, "count": len(boards)},
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
    )


def _validate_fqbn_and_port(fqbn: Optional[str], port: Optional[str], upload: bool) -> tuple[bool, str]:
    if fqbn is not None and str(fqbn).strip():
        clean_fqbn = str(fqbn).strip()
        if not _INVALID_FQBN_RE.match(clean_fqbn):
            return False, f"Invalid FQBN format: '{clean_fqbn}'."
    elif upload:
        return False, "A valid FQBN is required when upload=True."

    if port is not None and str(port).strip():
        clean_port = str(port).strip()
        if not _INVALID_PORT_RE.match(clean_port) or ".." in clean_port:
            return False, f"Invalid serial port value: '{clean_port}'."
    elif upload:
        return False, "A valid serial port is required when upload=True."

    return True, ""


def arduino_compile_and_upload(
    sketch_name: str,
    code: str,
    fqbn: Optional[str] = None,
    port: Optional[str] = None,
    upload: bool = False,
    sketches_root: Optional[Path] = None,
    cli_path: Optional[str] = None,
) -> ToolResult:
    """Write `<sketches_root>/<sketch_name>/<sketch_name>.ino`, compile, and optionally upload."""
    ok_name, clean_name, err_name = sanitize_sketch_name(sketch_name)
    if not ok_name:
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            stderr=err_name,
            error_code="INVALID_SKETCH_NAME",
            retryable=True,
        )

    ok_target, target_err = _validate_fqbn_and_port(fqbn, port, upload=bool(upload))
    if not ok_target:
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            stderr=target_err,
            error_code="INVALID_TARGET",
            retryable=False,
        )

    # Pre-flash static sanity check (<50ms)
    sanity = analyze_sketch(code, fqbn=fqbn)
    if upload and sanity.blocking:
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            data={"sanity": sanity.to_dict(), "phase": "sanity"},
            stderr="Pre-flash sanity check failed:\n" + "\n".join(sanity.errors),
            error_code="SANITY_CHECK_FAILED",
            retryable=True,
        )

    cli = cli_path or find_arduino_cli()
    if not cli:
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            data={"install_hint": _MISSING_INSTALL_HINT, "sanity": sanity.to_dict()},
            stderr=_MISSING_INSTALL_HINT,
            error_code="ARDUINO_CLI_MISSING",
            retryable=False,
        )

    root = Path(sketches_root) if sketches_root is not None else default_sketches_root()
    root_resolved = root.resolve()
    sketch_dir = (root_resolved / clean_name).resolve()
    if root_resolved not in sketch_dir.parents:
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            stderr="Resolved sketch directory escapes sketches_root.",
            error_code="PATH_TRAVERSAL_BLOCKED",
            retryable=False,
        )

    sketch_dir.mkdir(parents=True, exist_ok=True)
    ino_path = sketch_dir / f"{clean_name}.ino"
    # Best-effort Undo Ledger snapshot before overwriting/creating sketch
    try:
        from core.undo.ledger import get_default_ledger
        get_default_ledger().record_before_action(
            "arduino_sketch_write",
            str(ino_path),
            allowed_roots=[root_resolved],
        )
    except Exception:
        pass
    ino_path.write_text(code, encoding="utf-8")

    eff_fqbn = (fqbn or "arduino:avr:uno").strip()
    compile_cmd = [cli, "compile", "--fqbn", eff_fqbn, str(sketch_dir)]
    comp_proc, comp_err = _run_cli(compile_cmd, timeout=_DEFAULT_TIMEOUT_S)
    if comp_err == "ARDUINO_CLI_MISSING":
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            data={"sketch_path": str(ino_path), "install_hint": _MISSING_INSTALL_HINT},
            stderr=_MISSING_INSTALL_HINT,
            error_code="ARDUINO_CLI_MISSING",
            retryable=False,
        )
    if comp_err or comp_proc is None:
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            data={"sketch_path": str(ino_path)},
            stderr=f"arduino-cli compile failed: {comp_err}",
            error_code="TIMEOUT" if comp_err == "TIMEOUT" else "CLI_ERROR",
            retryable=(comp_err == "TIMEOUT"),
        )

    if comp_proc.returncode != 0:
        parsed_errors = parse_compiler_errors(comp_proc.stderr or "", comp_proc.stdout or "")
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            data={
                "sketch_path": str(ino_path),
                "fqbn": eff_fqbn,
                "errors": parsed_errors,
                "phase": "compile",
            },
            stdout=comp_proc.stdout or "",
            stderr=(comp_proc.stderr or comp_proc.stdout or f"Compile failed (exit {comp_proc.returncode})").strip(),
            error_code="COMPILE_ERROR",
            retryable=True,
        )

    if not upload:
        return ToolResult(
            ok=True,
            tool_name="arduino_compile_and_upload",
            data={"sketch_path": str(ino_path), "fqbn": eff_fqbn, "uploaded": False, "phase": "compile"},
            stdout=comp_proc.stdout or "",
            stderr=comp_proc.stderr or "",
        )

    clean_port = str(port).strip()
    upload_cmd = [cli, "upload", "-p", clean_port, "--fqbn", eff_fqbn, str(sketch_dir)]
    up_proc, up_err = _run_cli(upload_cmd, timeout=_DEFAULT_TIMEOUT_S)
    if up_err or up_proc is None:
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            data={"sketch_path": str(ino_path), "fqbn": eff_fqbn, "port": clean_port, "phase": "upload"},
            stderr=f"arduino-cli upload failed: {up_err}",
            error_code="TIMEOUT" if up_err == "TIMEOUT" else "UPLOAD_ERROR",
            retryable=False,
        )

    if up_proc.returncode != 0:
        return ToolResult(
            ok=False,
            tool_name="arduino_compile_and_upload",
            data={"sketch_path": str(ino_path), "fqbn": eff_fqbn, "port": clean_port, "phase": "upload"},
            stdout=up_proc.stdout or "",
            stderr=(up_proc.stderr or up_proc.stdout or f"Upload failed (exit {up_proc.returncode})").strip(),
            error_code="UPLOAD_ERROR",
            retryable=False,
        )

    return ToolResult(
        ok=True,
        tool_name="arduino_compile_and_upload",
        data={
            "sketch_path": str(ino_path),
            "fqbn": eff_fqbn,
            "port": clean_port,
            "uploaded": True,
            "phase": "upload",
        },
        stdout=((comp_proc.stdout or "") + "\n" + (up_proc.stdout or "")).strip(),
        stderr=(up_proc.stderr or "").strip(),
    )


__all__ = [
    "arduino_compile_and_upload",
    "arduino_list_boards",
    "default_sketches_root",
    "find_arduino_cli",
    "parse_compiler_errors",
]
