"""
core/terminal_agent.py — Intelligent Diagnose -> Plan -> Execute -> Verify Terminal Agent.

Never pastes commands blindly into the clipboard. Always:
1. Collects live OS/distro/shell/display/package-manager fingerprint (`core.env_fingerprint`).
2. Runs Tier 1 read-only diagnostics in background subprocesses to capture real stdout/stderr/exit_code.
3. Plans minimal fix + classifies command strictly into Tier 1 (SAFE), Tier 2 (STANDARD),
   or Tier 3 (PRIVILEGED — never auto-presses Enter; requires explanation + rollback note).
4. Creates automatic `.bak` backups before modifying user configuration files.
5. Opens/focuses native OS terminal and types character-by-character via `LiveTyper`
   under instant `KillSwitch` protection.
6. Verifies the outcome via read-only check after execution and adapts up to 3 retries max.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from core.env_fingerprint import (
    EnvironmentFingerprint,
    collect_env_fingerprint,
    format_env_prompt,
    pull_error_context,
)
from core.kill_switch import KillSwitch, get_kill_switch
from core.live_typer import LiveTypeResult, LiveTyper
from core.platform import get_platform_adapter
from core.terminal_controller import DEDICATED_TERMINAL_TITLE, TerminalController

log = logging.getLogger("bt7274.terminal_agent")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

TIER_BADGES = {1: "SAFE", 2: "STANDARD", 3: "PRIVILEGED"}

# Strict Tier 3 triggers (checked against full command & normalized segments)
_TIER3_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?:^|[;&|(\s])(?:sudo|doas|pkexec|gsudo|runas)\b", re.I), "Elevated privilege wrapper"),
    (re.compile(r"(?:^|[;&|(\s])su\s+(?:-|\w+)", re.I), "User switch / root shell"),
    (re.compile(r"\brm\s+(?:[^\s]*-[^\s]*[rf][^\s]*|\s*--recursive|\s*--force)", re.I), "Recursive or forced deletion (rm)"),
    (re.compile(r"\bRemove-Item\b.*\s-(?:Recurse|Force)\b", re.I), "Recursive/forced PowerShell deletion"),
    (re.compile(r"\b(?:rmdir|rd)\s+/s\b|\bdel\s+/(?:s|f)\b", re.I), "Recursive/forced Windows delete"),
    (re.compile(r"\b(?:dd|mkfs(?:\.[a-z0-9_]+)?|fdisk|parted|wipefs|diskpart|format)\b", re.I), "Disk / filesystem partition operation"),
    (re.compile(r"\b(?:reg\s+(?:add|delete|import)|regedit|Set-ItemProperty\s+HKLM:|Remove-ItemProperty)\b", re.I), "Registry modification"),
    (re.compile(r"\b(?:Stop-Process|kill\s+-9|killall|pkill|taskkill\s+/f)\b", re.I), "Force process termination"),
    (re.compile(r"\b(?:iptables|ip6tables|nft|ufw|firewall-cmd|netsh|pfctl)\b", re.I), "Firewall / network stack reset"),
    (re.compile(r"\bsystemctl\s+(?:--now\s+)?(?:stop|disable|mask|restart|enable)\b(?!.*--user)", re.I), "System-wide service state change"),
    (re.compile(r"\b(?:chmod\s+(?:777|-R)|chown\s+-R)\b", re.I), "Recursive or world-writable permission change"),
    (re.compile(r"\|\s*(?:sh|bash|zsh|pwsh|powershell|python\d*|perl)\b", re.I), "Pipe into shell interpreter"),
    (re.compile(r"\b(?:Invoke-Expression|iex)\b", re.I), "Dynamic PowerShell execution (IEX)"),
    (re.compile(r"-Verb\s+RunAs\b", re.I), "Windows UAC elevation"),
    (re.compile(r"\b(?:shutdown|reboot|poweroff|halt)\b", re.I), "System power state change"),
    (re.compile(r"(?:^|\s)(?:/etc/|/usr/|/boot/|/sys/|/System/|C:\\Windows\\)", re.I), "Touches protected system directory"),
]

# Commands/prefixes allowed for silent Tier 1 read-only diagnostics
_READONLY_CMDS = {
    "ls", "dir", "cat", "head", "tail", "grep", "egrep", "rg", "which", "where",
    "where.exe", "type", "stat", "file", "readlink", "realpath", "uname", "hostname",
    "hostnamectl", "lsb_release", "whoami", "id", "pwd", "env", "printenv", "ps",
    "pgrep", "ss", "netstat", "ip", "ifconfig", "uptime", "free", "df", "du", "lsblk",
    "lscpu", "lsusb", "lspci", "timedatectl", "localectl", "echo", "printf", "wc",
    "sort", "uniq", "cut", "tr", "sw_vers", "systeminfo", "tasklist", "ipconfig",
    "hostname.exe", "ver", "driverquery",
    # PowerShell read-only cmdlets (lowercased)
    "get-service", "get-eventlog", "get-winevent", "get-process", "get-childitem",
    "get-content", "test-path", "select-string", "get-netadapter", "get-netipaddress",
    "get-computerinfo", "get-command", "get-executionpolicy", "get-location",
}

_READONLY_SUBCOMMANDS: dict[str, set[str]] = {
    "systemctl": {"status", "is-active", "is-enabled", "list-units", "list-unit-files", "show"},
    "journalctl": {"-u", "-xe", "-n", "--no-pager", "-p", "-b", "--user", "--since", "-f"},
    "git": {"status", "diff", "log", "branch", "rev-parse", "remote", "show", "config"},
    "docker": {"ps", "images", "logs", "info", "version", "inspect"},
    "pacman": {"-q", "-qi", "-ql", "-qs", "-si", "-ss"},
    "apt-cache": {"policy", "show", "search", "madison"},
    "dpkg": {"-l", "-s", "-L", "--status"},
    "rpm": {"-q", "-qi", "-ql", "-qa"},
    "brew": {"list", "info", "doctor", "--version", "services"},
    "pip": {"list", "show", "--version", "check"},
    "pip3": {"list", "show", "--version", "check"},
    "npm": {"list", "ls", "view", "--version"},
    "winget": {"list", "show", "search", "--info", "--version"},
    "ydotool": {"--help"},
    "launchctl": {"list", "print"},
    "python": {"--version", "-v"},
    "python3": {"--version", "-v"},
    "node": {"--version", "-v"},
    "cargo": {"--version"},
    "rustc": {"--version"},
}

_SHELL_UNSAFE_RE = re.compile(r"[;&`]|>>?|<\(|<<|\$\(|\\n|\r|\n")


@dataclass
class RiskAssessment:
    tier: int                     # 1 | 2 | 3
    badge: str                    # SAFE | STANDARD | PRIVILEGED
    readonly_safe: bool           # True ONLY when safe for silent background subprocess execution
    requires_manual_enter: bool   # Always True for Tier 3
    reasons: list[str] = field(default_factory=list)
    rollback_note: str = ""


@dataclass
class DiagnosticResult:
    ok: bool
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    truncated: bool = False


@dataclass
class TerminalExecutionSnapshot:
    phase: str = "IDLE"           # IDLE | DIAGNOSING | PLANNING | TYPING | AWAITING ENTER | VERIFYING | COMPLETED | ABORTED | FALLBACK_HUD
    command: str = ""
    risk_tier: int = 1
    risk_badge: str = "SAFE"
    explanation: str = ""
    rollback_note: str = ""
    typed_preview: str = ""
    chars_typed: int = 0
    total_chars: int = 0
    countdown_sec: float = 0.0
    retry_count: int = 0
    max_retries: int = 3
    diagnostic_summary: str = ""
    setup_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _split_pipeline_segments(command: str) -> Optional[list[str]]:
    """Split purely on top-level `|` characters outside quotes; return None on parse error."""
    segments: list[str] = []
    cur: list[str] = []
    quote: Optional[str] = None
    escape = False
    for ch in command:
        if escape:
            cur.append(ch)
            escape = False
            continue
        if ch == "\\" and quote != "'":
            cur.append(ch)
            escape = True
            continue
        if ch in ("'", '"'):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            cur.append(ch)
            continue
        if ch == "|" and quote is None:
            seg = "".join(cur).strip()
            if not seg:
                return None
            segments.append(seg)
            cur = []
            continue
        cur.append(ch)
    if quote is not None:
        return None
    tail = "".join(cur).strip()
    if not tail:
        return None
    segments.append(tail)
    return segments


def _split_command_tokens(seg: str, posix: Optional[bool] = None) -> list[str]:
    """Split a command segment into argv tokens without leaving literal outer quotes on Windows."""
    is_posix = (os.name != "nt") if posix is None else bool(posix)
    raw = shlex.split(seg, posix=is_posix)
    if is_posix:
        return raw
    cleaned: list[str] = []
    for tok in raw:
        if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
            tok = tok[1:-1]
        cleaned.append(tok)
    return cleaned


def _norm_prog_name(raw_tok: str) -> str:
    """Normalize an executable path or command token to lowercase base name (stripping .exe/.cmd/.bat)."""
    name = os.path.basename((raw_tok or "").replace("\\", "/")).lower()
    if name not in _READONLY_CMDS and name.endswith((".exe", ".cmd", ".bat")):
        return name[:-4]
    return name


def _is_segment_readonly(seg: str) -> bool:
    """Strictly verify a single non-piped command segment is read-only safe."""
    try:
        tokens = _split_command_tokens(seg)
    except ValueError:
        return False
    if not tokens:
        return False

    prog = _norm_prog_name(tokens[0])
    args = [a.lower() for a in tokens[1:]]

    # Reject write/delete flags in tools like find / sed / awk / powershell / git config
    if prog == "find":
        return not any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for a in args)
    if prog == "sed":
        return "-i" not in args and not any(a.startswith("--in-place") for a in args)
    if prog == "git":
        sub = next((a for a in args if not a.startswith("-")), "")
        if sub == "config":
            return "--list" in args or "-l" in args or "--get" in args
        return sub in _READONLY_SUBCOMMANDS["git"]

    if prog in _READONLY_CMDS:
        return True

    if prog in _READONLY_SUBCOMMANDS:
        allowed_subs = _READONLY_SUBCOMMANDS[prog]
        if not args:
            return prog in ("systemctl", "journalctl", "docker")
        # For flags/subcommands like `systemctl --user status foo` or `pacman -Qi foo`
        for tok in args:
            if tok in allowed_subs:
                return True
        return False

    # Allow simple `--version` / `-V` checks on standard tools
    if len(args) == 1 and args[0] in ("--version", "-version", "-v"):
        return True

    return False


def _default_rollback_hint(command: str) -> str:
    low = (command or "").lower()
    if "rm " in low or "remove-item" in low or "del " in low:
        return "Deletion may be irreversible; inspect paths and ensure important files are backed up first."
    if "pacman" in low or "apt" in low or "dnf" in low or "winget" in low or "brew" in low:
        return "Can be reverted by uninstalling/downgrading the package via the same package manager."
    if "systemctl" in low or "stop-process" in low:
        return "Revert by starting/re-enabling the service or restarting the affected process."
    if "reg " in low or "set-itemproperty" in low:
        return "Export the target registry key before executing (`reg export`) to enable full restore."
    return "Verify command arguments carefully; BT-7274 holds before Enter so you remain in full control."


def classify_command(command: str, os_name: str = "") -> RiskAssessment:
    """Strictly classify a terminal command into Tier 1 (SAFE), Tier 2 (STANDARD), or Tier 3 (PRIVILEGED)."""
    cmd = (command or "").strip()
    if not cmd:
        return RiskAssessment(
            tier=3,
            badge="PRIVILEGED",
            readonly_safe=False,
            requires_manual_enter=True,
            reasons=["Empty command"],
        )

    t3_reasons: list[str] = []
    for pat, label in _TIER3_PATTERNS:
        if pat.search(cmd):
            t3_reasons.append(label)

    if t3_reasons:
        return RiskAssessment(
            tier=3,
            badge="PRIVILEGED",
            readonly_safe=False,
            requires_manual_enter=True,
            reasons=t3_reasons,
            rollback_note=_default_rollback_hint(cmd),
        )

    # Tier 1 check: reject redirects, chains, subshells, backticks, newlines
    if not _SHELL_UNSAFE_RE.search(cmd):
        segs = _split_pipeline_segments(cmd)
        if segs and all(_is_segment_readonly(s) for s in segs):
            return RiskAssessment(
                tier=1,
                badge="SAFE",
                readonly_safe=True,
                requires_manual_enter=False,
                reasons=["Read-only diagnostic command"],
            )

    # Everything else (package installs, user service restarts, file edits, chained shell commands) -> Tier 2
    return RiskAssessment(
        tier=2,
        badge="STANDARD",
        readonly_safe=False,
        requires_manual_enter=False,
        reasons=["State-changing or reversible user-space command"],
        rollback_note="User-space config edits receive automatic .bak backups before execution.",
    )


def backup_config_files(
    paths: list[str],
    cwd: Optional[str] = None,
) -> list[str]:
    """Create `.bak` backups for existing user-writable config files before modifying them."""
    created: list[str] = []
    base = Path(cwd).expanduser() if cwd else Path.cwd()
    for raw in paths:
        p_str = str(raw or "").strip()
        if not p_str:
            continue
        p = Path(p_str).expanduser()
        if not p.is_absolute():
            p = base / p
        try:
            if not p.is_file() or p.stat().st_size > 5 * 1024 * 1024:
                continue
            bak = Path(f"{p}.bak")
            if bak.exists():
                bak = Path(f"{p}.{int(time.time())}.bak")
            shutil.copy2(p, bak)
            created.append(str(bak))
            try:
                from core.undo import undo_stack
                orig_path, bak_path = p, bak
                undo_stack.push(
                    f"Restore {orig_path.name} from {bak_path.name}",
                    lambda o=orig_path, b=bak_path: shutil.copy2(b, o) if b.exists() else None,
                )
            except Exception:
                pass
        except Exception as exc:
            log.debug("Backup skipped for %s: %s", p, exc)
    return created


def _extract_candidate_config_paths(command: str) -> list[str]:
    """Detect edited user config paths in commands for proactive `.bak` creation."""
    matches = re.findall(r"(?:~|\$HOME|%APPDATA%|%USERPROFILE%|/home/[^/\s]+|C:\\Users\\[^\\\s]+)?[^\s'\"]+\.(?:conf|cfg|ini|json|ya?ml|toml|bashrc|zshrc|profile)", command or "", re.I)
    return list(dict.fromkeys(matches))


def run_readonly_diagnostic(
    command: str,
    cwd: Optional[str] = None,
    timeout: float = 12.0,
    max_output_chars: int = 8000,
) -> DiagnosticResult:
    """Safely run a Tier-1 read-only diagnostic command silently in a background subprocess."""
    assessment = classify_command(command)
    if not assessment.readonly_safe:
        return DiagnosticResult(
            ok=False,
            command=command,
            exit_code=-1,
            stdout="",
            stderr=f"Blocked silent execution: classified as Tier {assessment.tier} ({assessment.badge}): {', '.join(assessment.reasons)}",
            duration_ms=0,
        )

    work_dir = str(Path(cwd).expanduser()) if cwd else os.getcwd()
    if not os.path.isdir(work_dir):
        work_dir = str(Path.home())

    t0 = time.monotonic()
    segs = _split_pipeline_segments(command) or [command]
    kw: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "cwd": work_dir,
        "check": False,
    }
    if sys.platform == "win32":
        kw["creationflags"] = _CREATE_NO_WINDOW

    try:
        # Execute PowerShell / cmd builtins cleanly on Windows
        first_tokens = _split_command_tokens(segs[0])
        first_prog = _norm_prog_name(first_tokens[0]) if first_tokens else ""
        if sys.platform == "win32" and (first_prog.startswith("get-") or first_prog in ("test-path", "select-string") or len(segs) > 1):
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                **kw,
            )
        elif sys.platform == "win32" and first_prog in ("dir", "ver", "type"):
            proc = subprocess.run(
                ["cmd", "/d", "/c", command],
                **kw,
            )
        elif len(segs) == 1:
            argv = first_tokens
            proc = subprocess.run(argv, **kw)
        else:
            # Safe POSIX read-only pipeline (each segment already validated Tier 1)
            prev_proc = None
            procs: list[subprocess.Popen] = []
            for idx, seg in enumerate(segs):
                argv = shlex.split(seg, posix=True)
                p = subprocess.Popen(
                    argv,
                    stdin=prev_proc.stdout if prev_proc else None,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd=work_dir,
                )
                if prev_proc and prev_proc.stdout:
                    prev_proc.stdout.close()
                procs.append(p)
                prev_proc = p
            out_s, err_s = procs[-1].communicate(timeout=timeout)
            rc = procs[-1].returncode
            for p in procs[:-1]:
                p.wait(timeout=1.0)
            dur = int((time.monotonic() - t0) * 1000)
            trunc = len(out_s) > max_output_chars or len(err_s) > max_output_chars
            return DiagnosticResult(
                ok=(rc == 0),
                command=command,
                exit_code=int(rc),
                stdout=out_s[:max_output_chars],
                stderr=err_s[:max_output_chars],
                duration_ms=dur,
                truncated=trunc,
            )

        dur = int((time.monotonic() - t0) * 1000)
        out_s = proc.stdout or ""
        err_s = proc.stderr or ""
        trunc = len(out_s) > max_output_chars or len(err_s) > max_output_chars
        return DiagnosticResult(
            ok=(proc.returncode == 0),
            command=command,
            exit_code=int(proc.returncode),
            stdout=out_s[:max_output_chars],
            stderr=err_s[:max_output_chars],
            duration_ms=dur,
            truncated=trunc,
        )
    except subprocess.TimeoutExpired:
        dur = int((time.monotonic() - t0) * 1000)
        return DiagnosticResult(
            ok=False,
            command=command,
            exit_code=-2,
            stdout="",
            stderr=f"Diagnostic command timed out after {timeout:.1f}s.",
            duration_ms=dur,
        )
    except FileNotFoundError as exc:
        dur = int((time.monotonic() - t0) * 1000)
        return DiagnosticResult(
            ok=False,
            command=command,
            exit_code=127,
            stdout="",
            stderr=f"Binary not found: {exc}",
            duration_ms=dur,
        )
    except Exception as exc:
        dur = int((time.monotonic() - t0) * 1000)
        return DiagnosticResult(
            ok=False,
            command=command,
            exit_code=-1,
            stdout="",
            stderr=str(exc),
            duration_ms=dur,
        )


def _strip_json_fences(raw: str) -> str:
    txt = (raw or "").strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.I)
    txt = re.sub(r"\s*```$", "", txt)
    m = re.search(r"\{.*\}", txt, re.S)
    return m.group(0) if m else txt


def _parse_json_obj(raw: str) -> dict[str, Any]:
    cleaned = _strip_json_fences(raw)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


@dataclass
class _PendingVerifySession:
    goal: str
    error_context: str
    cwd: str
    verify_command: str
    session_mode: str
    preferred_terminal: str
    attempt: int
    max_retries: int
    history: list[str]
    fingerprint: EnvironmentFingerprint


class TerminalAgent:
    """Orchestrates Diagnose -> Plan -> Execute (Live Typing) -> Verify workflows."""

    def __init__(
        self,
        kill_switch: Optional[KillSwitch] = None,
        controller: Optional[TerminalController] = None,
        typer: Optional[LiveTyper] = None,
    ) -> None:
        self._ks = kill_switch or get_kill_switch()
        self._controller = controller or TerminalController()
        self._typer = typer or LiveTyper(kill_switch=self._ks)
        self._lock = threading.RLock()
        self._listeners: list[Callable[[TerminalExecutionSnapshot], None]] = []
        self._snapshot = TerminalExecutionSnapshot()
        self._pending_verify: Optional[_PendingVerifySession] = None

        self._ks.register_abort_callback(self._on_abort)

    def subscribe(self, cb: Callable[[TerminalExecutionSnapshot], None]) -> None:
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)
        try:
            cb(self._snapshot)
        except Exception:
            pass

    def unsubscribe(self, cb: Callable[[TerminalExecutionSnapshot], None]) -> None:
        with self._lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    def snapshot(self) -> TerminalExecutionSnapshot:
        with self._lock:
            return self._snapshot

    def _emit(self, **updates: Any) -> TerminalExecutionSnapshot:
        with self._lock:
            data = self._snapshot.to_dict()
            data.update(updates)
            self._snapshot = TerminalExecutionSnapshot(**data)
            snap = self._snapshot
            cbs = list(self._listeners)
        for cb in cbs:
            try:
                cb(snap)
            except Exception:
                pass
        return snap

    def _on_abort(self, reason: str) -> None:
        self._typer.cancel_pending_enter()
        with self._lock:
            self._pending_verify = None
        self._emit(
            phase="ABORTED",
            countdown_sec=0.0,
            explanation=f"Execution aborted by Pilot ({reason}).",
        )

    def dismiss_card(self) -> None:
        with self._lock:
            self._pending_verify = None
        self._emit(
            phase="IDLE",
            command="",
            explanation="",
            rollback_note="",
            typed_preview="",
            chars_typed=0,
            total_chars=0,
            countdown_sec=0.0,
            diagnostic_summary="",
            setup_hint="",
        )

    def abort(self, reason: str = "HUD STOP button") -> str:
        self._ks.trigger(reason)
        return "Execution aborted by Pilot."

    def send_ctrl_c(self) -> str:
        res = self._controller.send_ctrl_c()
        return res.message

    def approve_enter(self) -> str:
        """Triggered from HUD 'Approve / Enter' button; refocuses terminal, presses Enter, then verifies."""
        pref = ""
        try:
            from memory.config_manager import get_terminal_config
            pref = str(get_terminal_config().get("preferred_terminal") or "")
        except Exception:
            pass

        ok = self._typer.approve_enter_now(focus_terminal=True, preferred_terminal=pref)
        if not ok:
            self._emit(phase="AWAITING ENTER", explanation="Could not send Enter automatically — press Enter inside terminal.")
            return "Press Enter inside your terminal window to run the typed command."

        with self._lock:
            pv = self._pending_verify
            self._pending_verify = None

        if pv is not None:
            threading.Thread(
                target=self._post_enter_verify_and_adapt,
                args=(pv,),
                daemon=True,
                name="bt-term-verify",
            ).start()
            return "Approved and pressed Enter — verifying command outcome."

        self._emit(phase="COMPLETED", countdown_sec=0.0, explanation="Enter sent to terminal.")
        return "Enter sent to terminal."

    # ── AI Planning Helpers ───────────────────────────────────────────────────

    def _ai_generate(self, prompt: str) -> str:
        try:
            from core.ai_router import get_ai_router
            return get_ai_router().generate_text(prompt, timeout_s=35.0)
        except Exception as exc:
            log.debug("AI router unavailable during terminal planning: %s", exc)
            return ""

    def _default_diagnostics_for_env(self, goal: str, fp: EnvironmentFingerprint) -> list[str]:
        """Deterministic safe fallback diagnostics if AI planning fails/offline."""
        low = (goal or "").lower()
        cmds: list[str] = []
        if any(k in low for k in ("service", "daemon")):
            cmds.append("Get-Service | Select-Object -First 15")
        cmds.append("Get-Location")
        cmds.append("python --version")
        return cmds[:3]

    def _plan_diagnostics(
        self,
        goal: str,
        fp: EnvironmentFingerprint,
        error_ctx: dict[str, str],
    ) -> list[str]:
        prompt = (
            "You are BT-7274's Windows Terminal Diagnostic Planner.\n"
            f"{format_env_prompt(fp, error_ctx)}\n\n"
            f"TASK / ERROR TO INVESTIGATE:\n{goal}\n\n"
            "Return STRICT JSON with key `diagnostics`: a list of 1 to 3 SAFE READ-ONLY Windows/PowerShell inspection commands "
            "tailored to THIS EXACT environment to verify root cause (NO writes, NO elevation, NO restarts).\n"
            'Example: {"diagnostics": ["Get-Service", "where.exe python"]}'
        )
        raw = self._ai_generate(prompt)
        parsed = _parse_json_obj(raw)
        cands = parsed.get("diagnostics") if isinstance(parsed.get("diagnostics"), list) else []
        safe_cmds: list[str] = []
        for c in cands:
            s = str(c or "").strip()
            if s and classify_command(s, fp.os_name).readonly_safe:
                safe_cmds.append(s)
        if not safe_cmds:
            return self._default_diagnostics_for_env(goal, fp)
        return safe_cmds[:3]

    def _plan_fix(
        self,
        goal: str,
        fp: EnvironmentFingerprint,
        error_ctx: dict[str, str],
        diag_results: list[DiagnosticResult],
        attempt_history: list[str],
    ) -> dict[str, Any]:
        diag_block = "\n".join(
            f"$ {d.command} -> exit={d.exit_code}\nSTDOUT: {d.stdout.strip() or '(empty)'}\nSTDERR: {d.stderr.strip() or '(empty)'}"
            for d in diag_results
        )
        hist_block = "\n".join(attempt_history) if attempt_history else "(none yet)"

        prompt = (
            "You are BT-7274's Cross-Platform Terminal Fix Planner.\n"
            f"{format_env_prompt(fp, error_ctx)}\n\n"
            f"PILOT GOAL / ISSUE:\n{goal}\n\n"
            f"ACTUAL READ-ONLY DIAGNOSTIC OUTPUT:\n{diag_block}\n\n"
            f"PREVIOUS FIX ATTEMPTS:\n{hist_block}\n\n"
            "Produce a SINGLE minimal, reversible fix command appropriate for the detected OS and shell.\n"
            "Rules:\n"
            "- NEVER use tools from the wrong OS or distro.\n"
            "- If the issue is resolved or no command is needed, return `\"resolved\": true` and empty command.\n"
            "- Prefer user-space reversible commands (Tier 2) over privileged/destructive commands (Tier 3).\n"
            "- Provide a concise 1-line `explanation`, a `rollback_note`, optional `target_files` list, and a READ-ONLY `verify_command`.\n"
            "Return STRICT JSON ONLY:\n"
            '{"resolved": false, "diagnosis": "...", "command": "...", "explanation": "...", '
            '"rollback_note": "...", "target_files": [], "verify_command": "..."}'
        )
        raw = self._ai_generate(prompt)
        return _parse_json_obj(raw)

    def _verify_outcome(
        self,
        verify_command: str,
        goal: str,
        fp: EnvironmentFingerprint,
    ) -> tuple[bool, DiagnosticResult | None]:
        vcmd = (verify_command or "").strip()
        if not vcmd or not classify_command(vcmd, fp.os_name).readonly_safe:
            return True, None
        res = run_readonly_diagnostic(vcmd, cwd=fp.cwd, timeout=10.0)
        return bool(res.ok), res

    # ── Public Entry Points ───────────────────────────────────────────────────

    def run_diagnostics_only(
        self,
        goal: str = "Inspect system environment",
        commands: Optional[list[str]] = None,
        cwd: Optional[str] = None,
        error_text: str = "",
    ) -> tuple[EnvironmentFingerprint, list[DiagnosticResult]]:
        """Phase 1: Collect fingerprint + execute safe read-only diagnostics silently."""
        seq = self._ks.arm()
        try:
            fp = collect_env_fingerprint(refresh=True, cwd=cwd)
            err_ctx = pull_error_context(explicit_error=error_text)
            self._emit(
                phase="DIAGNOSING",
                command="",
                risk_tier=1,
                risk_badge="SAFE",
                explanation="Inspecting live system environment and running read-only diagnostics.",
                rollback_note="",
                retry_count=0,
            )

            to_run: list[str] = []
            if commands:
                for c in commands:
                    sc = str(c or "").strip()
                    if sc and classify_command(sc, fp.os_name).readonly_safe:
                        to_run.append(sc)
            if not to_run:
                to_run = self._plan_diagnostics(goal, fp, err_ctx)

            results: list[DiagnosticResult] = []
            for cmd in to_run:
                if self._ks.is_triggered():
                    self._on_abort("Kill switch during diagnostics")
                    break
                results.append(run_readonly_diagnostic(cmd, cwd=fp.cwd))

            summary = "; ".join(f"{r.command} (exit {r.exit_code})" for r in results)
            if not self._ks.is_triggered():
                self._emit(phase="COMPLETED", diagnostic_summary=summary)
            return fp, results
        finally:
            self._ks.disarm(seq)

    def type_command_safely(
        self,
        command: str,
        *,
        explanation: str = "Executing requested terminal command.",
        rollback_note: str = "",
        cwd: Optional[str] = None,
        session_mode: str = "auto",
        preferred_terminal: str = "",
        target_files: Optional[list[str]] = None,
        verify_command: str = "",
        enter_mode: Optional[str] = None,
    ) -> dict[str, Any]:
        """Classify command, back up config files, focus/open terminal, and type character-by-character."""
        clean_cmd = (command or "").strip()
        if not clean_cmd:
            return {"ok": False, "status": "error", "message": "No command provided."}

        seq = self._ks.arm()
        try:
            fp = collect_env_fingerprint(refresh=False, cwd=cwd)
            risk = classify_command(clean_cmd, fp.os_name)
            rb_note = (rollback_note or risk.rollback_note or "").strip()

            # Automatic .bak backups for Tier 2 config modifications
            backups: list[str] = []
            if risk.tier <= 2:
                cand_files = list(target_files or []) + _extract_candidate_config_paths(clean_cmd)
                if cand_files:
                    backups = backup_config_files(cand_files, cwd=fp.cwd)

            self._emit(
                phase="TYPING",
                command=clean_cmd,
                risk_tier=risk.tier,
                risk_badge=risk.badge,
                explanation=explanation or f"Tier {risk.tier} ({risk.badge}): {', '.join(risk.reasons)}",
                rollback_note=rb_note,
                typed_preview="",
                chars_typed=0,
                total_chars=len(clean_cmd),
                countdown_sec=0.0,
                setup_hint="",
            )

            focus_res = self._controller.ensure_terminal_ready(
                session_mode=session_mode,
                working_dir=fp.cwd,
                preferred=preferred_terminal,
                kill_switch=self._ks,
            )
            if self._ks.is_triggered():
                return {"ok": False, "status": "aborted", "message": "Execution aborted by Pilot."}
            if not focus_res.ok:
                self._emit(
                    phase="FALLBACK_HUD",
                    explanation=f"Terminal unavailable: {focus_res.message}",
                    setup_hint=fp.typing_diagnostic,
                )
                return {"ok": False, "status": "fallback_hud", "command": clean_cmd, "message": focus_res.message}

            def _on_prog(typed: int, total: int, prev: str) -> None:
                self._emit(phase="TYPING", chars_typed=typed, total_chars=total, typed_preview=prev)

            def _on_phase(ph: str, meta: dict) -> None:
                self._emit(
                    phase=ph,
                    countdown_sec=float(meta.get("countdown", 0.0)),
                )

            res: LiveTypeResult = self._typer.type_command(
                clean_cmd,
                risk_tier=risk.tier,
                enter_mode=enter_mode,
                on_progress=_on_prog,
                on_phase=_on_phase,
            )

            if res.status == "aborted":
                self._emit(phase="ABORTED", countdown_sec=0.0, explanation=res.message)
                return {"ok": False, "status": "aborted", "command": clean_cmd, "chars_typed": res.chars_typed, "message": res.message}

            if res.status == "fallback_hud":
                self._emit(
                    phase="FALLBACK_HUD",
                    countdown_sec=0.0,
                    explanation=res.message,
                    setup_hint=res.setup_hint or fp.typing_diagnostic,
                )
                return {
                    "ok": False,
                    "status": "fallback_hud",
                    "command": clean_cmd,
                    "message": res.message,
                    "setup_hint": res.setup_hint,
                    "backups": backups,
                }

            if res.status == "awaiting_enter":
                with self._lock:
                    if verify_command:
                        self._pending_verify = _PendingVerifySession(
                            goal=explanation,
                            error_context="",
                            cwd=fp.cwd,
                            verify_command=verify_command,
                            session_mode=session_mode,
                            preferred_terminal=preferred_terminal,
                            attempt=0,
                            max_retries=1,
                            history=[clean_cmd],
                            fingerprint=fp,
                        )
                self._emit(
                    phase="AWAITING ENTER",
                    countdown_sec=0.0,
                    explanation=explanation or res.message,
                    rollback_note=rb_note,
                )
                return {
                    "ok": True,
                    "status": "awaiting_enter",
                    "command": clean_cmd,
                    "tier": risk.tier,
                    "badge": risk.badge,
                    "rollback_note": rb_note,
                    "backups": backups,
                    "message": res.message,
                }

            # Completed + Enter pressed (countdown mode finished)
            if verify_command:
                self._emit(phase="VERIFYING", countdown_sec=0.0, explanation=f"Verifying: {verify_command}")
                time.sleep(1.2)
                v_ok, v_res = self._verify_outcome(verify_command, explanation, fp)
                v_sum = f"Verify '{verify_command}' exit={v_res.exit_code}" if v_res else "Verification complete"
                self._emit(phase="COMPLETED", diagnostic_summary=v_sum)
                return {
                    "ok": v_ok,
                    "status": "completed",
                    "command": clean_cmd,
                    "verified": v_ok,
                    "verify_output": (v_res.stdout + "\n" + v_res.stderr).strip() if v_res else "",
                    "backups": backups,
                    "message": res.message,
                }

            self._emit(phase="COMPLETED", countdown_sec=0.0, explanation=res.message)
            return {
                "ok": True,
                "status": "completed",
                "command": clean_cmd,
                "tier": risk.tier,
                "badge": risk.badge,
                "backups": backups,
                "message": res.message,
            }
        finally:
            self._ks.disarm(seq)

    def diagnose_and_fix(
        self,
        goal: str,
        *,
        error_text: str = "",
        diagnostic_commands: Optional[list[str]] = None,
        cwd: Optional[str] = None,
        session_mode: str = "auto",
        preferred_terminal: str = "",
        max_retries: Optional[int] = None,
        _attempt: int = 0,
        _history: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Full Diagnose -> Plan -> Execute (Live Type) -> Verify pipeline (capped at 3 retries)."""
        try:
            from memory.config_manager import get_terminal_config
            cfg_retries = int(get_terminal_config().get("max_retries", 3))
        except Exception:
            cfg_retries = 3
        cap_retries = max(1, min(3, int(max_retries if max_retries is not None else cfg_retries)))
        attempt = int(_attempt)
        history = list(_history or [])

        seq = self._ks.arm()
        try:
            fp = collect_env_fingerprint(refresh=(attempt == 0), cwd=cwd)
            err_ctx = pull_error_context(explicit_error=error_text)

            self._emit(
                phase="DIAGNOSING",
                command="",
                risk_tier=1,
                risk_badge="SAFE",
                explanation="Collecting OS fingerprint and running read-only diagnostics...",
                rollback_note="",
                retry_count=attempt,
                max_retries=cap_retries,
                countdown_sec=0.0,
            )

            diag_cmds: list[str] = []
            if diagnostic_commands and attempt == 0:
                diag_cmds = [c for c in diagnostic_commands if classify_command(c, fp.os_name).readonly_safe]
            if not diag_cmds:
                diag_cmds = self._plan_diagnostics(goal, fp, err_ctx)

            diag_results: list[DiagnosticResult] = []
            for dcmd in diag_cmds:
                if self._ks.is_triggered():
                    return {"ok": False, "status": "aborted", "message": "Execution aborted by Pilot."}
                diag_results.append(run_readonly_diagnostic(dcmd, cwd=fp.cwd))

            diag_summary = " | ".join(
                f"{d.command} (exit {d.exit_code})" for d in diag_results
            )
            self._emit(phase="PLANNING", diagnostic_summary=diag_summary, explanation="Analyzing real diagnostic output...")

            if self._ks.is_triggered():
                return {"ok": False, "status": "aborted", "message": "Execution aborted by Pilot."}

            plan = self._plan_fix(goal, fp, err_ctx, diag_results, history)
            if self._ks.is_triggered():
                return {"ok": False, "status": "aborted", "message": "Execution aborted by Pilot."}

            if bool(plan.get("resolved")):
                diag_msg = str(plan.get("diagnosis") or "Diagnostics indicate issue is already resolved.")
                self._emit(phase="COMPLETED", command="", explanation=diag_msg)
                return {
                    "ok": True,
                    "status": "resolved",
                    "diagnosis": diag_msg,
                    "diagnostics": [asdict(d) for d in diag_results],
                }

            cmd = str(plan.get("command") or "").strip()
            if not cmd:
                msg = str(plan.get("diagnosis") or "Diagnostics gathered; unable to determine safe fix automatically.")
                self._emit(phase="COMPLETED", explanation=msg)
                return {
                    "ok": False,
                    "status": "no_plan",
                    "message": msg,
                    "diagnostics": [asdict(d) for d in diag_results],
                }

            explanation = str(plan.get("explanation") or plan.get("diagnosis") or "Apply diagnosed fix.").strip()
            rollback = str(plan.get("rollback_note") or "").strip()
            target_files = plan.get("target_files") if isinstance(plan.get("target_files"), list) else []
            verify_cmd = str(plan.get("verify_command") or "").strip()

            risk = classify_command(cmd, fp.os_name)
            if not rollback and risk.tier >= 3:
                rollback = risk.rollback_note

            if risk.tier <= 2:
                cand_files = [str(x) for x in target_files] + _extract_candidate_config_paths(cmd)
                backup_config_files(cand_files, cwd=fp.cwd)

            history.append(f"Attempt {attempt + 1}: {cmd}")
            self._emit(
                phase="TYPING",
                command=cmd,
                risk_tier=risk.tier,
                risk_badge=risk.badge,
                explanation=explanation,
                rollback_note=rollback,
                typed_preview="",
                chars_typed=0,
                total_chars=len(cmd),
                retry_count=attempt,
                max_retries=cap_retries,
                diagnostic_summary=diag_summary,
            )

            focus_res = self._controller.ensure_terminal_ready(
                session_mode=session_mode,
                working_dir=fp.cwd,
                preferred=preferred_terminal,
                kill_switch=self._ks,
            )
            if self._ks.is_triggered():
                return {"ok": False, "status": "aborted", "message": "Execution aborted by Pilot."}
            if not focus_res.ok:
                self._emit(
                    phase="FALLBACK_HUD",
                    explanation=focus_res.message,
                    setup_hint=fp.typing_diagnostic,
                )
                return {
                    "ok": False,
                    "status": "fallback_hud",
                    "command": cmd,
                    "tier": risk.tier,
                    "badge": risk.badge,
                    "explanation": explanation,
                    "rollback_note": rollback,
                    "message": focus_res.message,
                    "diagnostics": [asdict(d) for d in diag_results],
                }

            res = self._typer.type_command(
                cmd,
                risk_tier=risk.tier,
                on_progress=lambda typed, total, prev: self._emit(
                    phase="TYPING", chars_typed=typed, total_chars=total, typed_preview=prev
                ),
                on_phase=lambda ph, meta: self._emit(
                    phase=ph, countdown_sec=float(meta.get("countdown", 0.0))
                ),
            )

            if res.status == "aborted":
                self._emit(phase="ABORTED", countdown_sec=0.0, explanation=res.message)
                return {"ok": False, "status": "aborted", "command": cmd, "message": res.message}

            if res.status == "fallback_hud":
                self._emit(
                    phase="FALLBACK_HUD",
                    countdown_sec=0.0,
                    explanation=res.message,
                    setup_hint=res.setup_hint or fp.typing_diagnostic,
                )
                return {
                    "ok": False,
                    "status": "fallback_hud",
                    "command": cmd,
                    "tier": risk.tier,
                    "badge": risk.badge,
                    "explanation": explanation,
                    "rollback_note": rollback,
                    "message": res.message,
                    "setup_hint": res.setup_hint,
                    "diagnostics": [asdict(d) for d in diag_results],
                }

            if res.status == "awaiting_enter":
                with self._lock:
                    self._pending_verify = _PendingVerifySession(
                        goal=goal,
                        error_context=error_text,
                        cwd=fp.cwd,
                        verify_command=verify_cmd,
                        session_mode=session_mode,
                        preferred_terminal=preferred_terminal,
                        attempt=attempt,
                        max_retries=cap_retries,
                        history=history,
                        fingerprint=fp,
                    )
                self._emit(
                    phase="AWAITING ENTER",
                    countdown_sec=0.0,
                    explanation=explanation,
                    rollback_note=rollback,
                )
                return {
                    "ok": True,
                    "status": "awaiting_enter",
                    "command": cmd,
                    "tier": risk.tier,
                    "badge": risk.badge,
                    "diagnosis": str(plan.get("diagnosis") or ""),
                    "explanation": explanation,
                    "rollback_note": rollback,
                    "verify_command": verify_cmd,
                    "diagnostics": [asdict(d) for d in diag_results],
                    "message": res.message,
                }

            # Executed via Tier 2 countdown -> run Verify & Adapt (up to max_retries=3)
            self._emit(phase="VERIFYING", countdown_sec=0.0, explanation=f"Verifying via: {verify_cmd or 'status check'}")
            if self._ks.wait_abortable(1.2):
                return {"ok": False, "status": "aborted", "message": "Execution aborted by Pilot."}

            v_ok, v_res = self._verify_outcome(verify_cmd, goal, fp)
            if v_ok:
                self._emit(
                    phase="COMPLETED",
                    explanation="Command verified successfully.",
                    diagnostic_summary=f"Verified exit={v_res.exit_code}" if v_res else "Executed cleanly",
                )
                return {
                    "ok": True,
                    "status": "completed",
                    "command": cmd,
                    "tier": risk.tier,
                    "badge": risk.badge,
                    "verified": True,
                    "verify_output": (v_res.stdout + "\n" + v_res.stderr).strip() if v_res else "",
                    "diagnostics": [asdict(d) for d in diag_results],
                }

            # Verification failed -> adapt if retries remain
            new_err = (v_res.stderr or v_res.stdout or "") if v_res else "Verification failed."
            if attempt + 1 < cap_retries and not self._ks.is_triggered():
                return self.diagnose_and_fix(
                    goal,
                    error_text=new_err,
                    cwd=fp.cwd,
                    session_mode=session_mode,
                    preferred_terminal=preferred_terminal,
                    max_retries=cap_retries,
                    _attempt=attempt + 1,
                    _history=history,
                )

            self._emit(
                phase="COMPLETED",
                retry_count=attempt + 1,
                explanation=f"Paused after {cap_retries} attempts — inspect terminal output.",
                diagnostic_summary=new_err[:160],
            )
            return {
                "ok": False,
                "status": "max_retries_reached",
                "command": cmd,
                "attempts": attempt + 1,
                "max_retries": cap_retries,
                "verify_error": new_err,
                "message": f"Reached max {cap_retries} troubleshooting retries; pausing for Pilot input.",
            }
        finally:
            self._ks.disarm(seq)

    def _post_enter_verify_and_adapt(self, pv: _PendingVerifySession) -> None:
        self._emit(
            phase="VERIFYING",
            countdown_sec=0.0,
            explanation=f"Verifying execution ({pv.verify_command or 'post-check'})...",
        )
        if self._ks.wait_abortable(1.6):
            return

        if not pv.verify_command:
            self._emit(phase="COMPLETED", explanation="Command executed in terminal.")
            return

        v_ok, v_res = self._verify_outcome(pv.verify_command, pv.goal, pv.fingerprint)
        if v_ok:
            self._emit(
                phase="COMPLETED",
                explanation="Verification passed cleanly.",
                diagnostic_summary=f"{pv.verify_command} -> exit {v_res.exit_code}" if v_res else "",
            )
            return

        new_err = (v_res.stderr or v_res.stdout or "") if v_res else "Verification failed."
        if pv.attempt + 1 < pv.max_retries and not self._ks.is_triggered():
            self.diagnose_and_fix(
                pv.goal,
                error_text=new_err,
                cwd=pv.cwd,
                session_mode=pv.session_mode,
                preferred_terminal=pv.preferred_terminal,
                max_retries=pv.max_retries,
                _attempt=pv.attempt + 1,
                _history=pv.history,
            )
        else:
            self._emit(
                phase="COMPLETED",
                retry_count=pv.attempt + 1,
                explanation=f"Paused after {pv.max_retries} retries: {new_err[:120]}",
                diagnostic_summary=new_err[:160],
            )


_AGENT_SINGLETON: Optional[TerminalAgent] = None


def get_terminal_agent() -> TerminalAgent:
    global _AGENT_SINGLETON
    if _AGENT_SINGLETON is None:
        _AGENT_SINGLETON = TerminalAgent()
    return _AGENT_SINGLETON
