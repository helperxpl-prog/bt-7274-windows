"""
core/qol/cpu_boost.py — Cross-platform CPU Boost / Turbo toggle for BT-7274.

Supports:
  - Linux: AMD/generic `/sys/devices/system/cpu/cpufreq/boost` (1=on, 0=off) and
           Intel `/sys/devices/system/cpu/intel_pstate/no_turbo` (0=on, 1=off).
           Uses direct write if writable, otherwise clean `pkexec tee` (`shell=False`)
           with an actionable one-line udev/tmpfiles permission hint on failure.
  - Windows: `powercfg` (`SUB_PROCESSOR PERFBOOSTMODE` -> 0=disabled, 2=aggressive/enabled)
             applied cleanly to both AC and DC on `SCHEME_CURRENT`.
  - macOS (darwin): soft-fail message explaining OS restriction.

Never uses `shell=True`, never stores passwords, and never crashes the assistant loop.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("bt7274.qol.cpu_boost")

LINUX_AMD_BOOST_PATH = Path("/sys/devices/system/cpu/cpufreq/boost")
LINUX_INTEL_NO_TURBO_PATH = Path("/sys/devices/system/cpu/intel_pstate/no_turbo")

_WINDOWS_PERFBOOST_DISABLE = "0"
_WINDOWS_PERFBOOST_ENABLE = "2"

_LINUX_PERM_HINT = (
    "Permission denied writing CPU boost sysfs node. To allow passwordless toggling on EndeavourOS/Arch:\n"
    '  echo \'w /sys/devices/system/cpu/cpufreq/boost - - - - -\' | sudo tee /etc/tmpfiles.d/cpu-boost.conf\n'
    "Or add a udev rule / grant group write permission to /sys/devices/system/cpu/cpufreq/boost."
)


def _find_linux_boost_node(
    amd_path: Path = LINUX_AMD_BOOST_PATH,
    intel_path: Path = LINUX_INTEL_NO_TURBO_PATH,
) -> tuple[Optional[Path], bool]:
    """Return `(sysfs_path, inverted)` where `inverted=True` means `0` is boost ON."""
    if amd_path.exists():
        return amd_path, False
    if intel_path.exists():
        return intel_path, True
    return None, False


def get_cpu_boost_status(
    *,
    platform_override: Optional[str] = None,
    amd_path: Path = LINUX_AMD_BOOST_PATH,
    intel_path: Path = LINUX_INTEL_NO_TURBO_PATH,
    run_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Read current CPU Boost state (`enabled: bool | None`) without requiring root."""
    plat = (platform_override or sys.platform).lower()
    runner = run_fn or subprocess.run

    if plat.startswith("linux"):
        node, inverted = _find_linux_boost_node(amd_path, intel_path)
        if node is None:
            return {
                "ok": False,
                "enabled": None,
                "backend": "linux_sysfs",
                "node": None,
                "message": "CPU boost sysfs interface not found on this kernel.",
            }
        try:
            raw = node.read_text(encoding="utf-8").strip()
            val = int(raw)
            enabled = (val == 0) if inverted else (val == 1)
            return {
                "ok": True,
                "enabled": enabled,
                "backend": "linux_sysfs",
                "node": str(node),
                "message": f"CPU Boost is {'ON' if enabled else 'OFF'} ({node}).",
            }
        except Exception as exc:
            return {
                "ok": False,
                "enabled": None,
                "backend": "linux_sysfs",
                "node": str(node),
                "message": f"Failed reading CPU boost state from {node}: {exc}",
            }

    if plat == "win32":
        powercfg = shutil.which("powercfg") or "powercfg"
        try:
            proc = runner(
                [powercfg, "/QUERY", "SCHEME_CURRENT", "SUB_PROCESSOR", "PERFBOOSTMODE"],
                shell=False,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            out = getattr(proc, "stdout", "") or ""
            if getattr(proc, "returncode", 1) != 0:
                return {
                    "ok": False,
                    "enabled": None,
                    "backend": "windows_powercfg",
                    "message": (getattr(proc, "stderr", "") or out or "powercfg query failed.").strip(),
                }
            # Match AC setting index first (hex, e.g. 0x00000000 or 0x00000002)
            m = re.search(r"Current AC Power Setting Index:\s*0x([0-9a-fA-F]+)", out)
            if m:
                idx = int(m.group(1), 16)
                enabled = idx != 0
                return {
                    "ok": True,
                    "enabled": enabled,
                    "backend": "windows_powercfg",
                    "mode_index": idx,
                    "message": f"CPU Boost is {'ON' if enabled else 'OFF'} (Windows mode {idx}).",
                }
            return {
                "ok": False,
                "enabled": None,
                "backend": "windows_powercfg",
                "message": "Could not parse PERFBOOSTMODE from powercfg output.",
            }
        except FileNotFoundError:
            return {
                "ok": False,
                "enabled": None,
                "backend": "windows_powercfg",
                "message": "powercfg binary not found on PATH.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "enabled": None,
                "backend": "windows_powercfg",
                "message": f"powercfg query error: {exc}",
            }

    return {
        "ok": False,
        "enabled": None,
        "backend": "unsupported",
        "message": "CPU Boost toggle is not directly controllable on macOS without third-party kernel tools.",
    }


def set_cpu_boost(
    enabled: bool,
    *,
    platform_override: Optional[str] = None,
    amd_path: Path = LINUX_AMD_BOOST_PATH,
    intel_path: Path = LINUX_INTEL_NO_TURBO_PATH,
    run_fn: Optional[Callable[..., Any]] = None,
    allow_pkexec: bool = True,
) -> dict[str, Any]:
    """Enable or disable CPU Boost cleanly across Linux & Windows."""
    target = bool(enabled)
    plat = (platform_override or sys.platform).lower()
    runner = run_fn or subprocess.run

    if plat.startswith("linux"):
        node, inverted = _find_linux_boost_node(amd_path, intel_path)
        if node is None:
            return {
                "ok": False,
                "enabled": None,
                "backend": "linux_sysfs",
                "message": "CPU boost sysfs interface not found on this kernel.",
            }
        raw_val = ("0" if target else "1") if inverted else ("1" if target else "0")

        # 1. Try direct write first (works when udev/tmpfiles grants write access or running elevated)
        try:
            node.write_text(f"{raw_val}\n", encoding="utf-8")
            return {
                "ok": True,
                "enabled": target,
                "backend": "linux_sysfs_direct",
                "node": str(node),
                "message": f"CPU Boost turned {'ON' if target else 'OFF'}.",
            }
        except PermissionError:
            pass
        except Exception as exc:
            return {
                "ok": False,
                "enabled": None,
                "backend": "linux_sysfs_direct",
                "node": str(node),
                "message": f"Failed writing {node}: {exc}",
            }

        # 2. Safe privilege elevation via pkexec tee (strictly shell=False)
        pkexec_bin = shutil.which("pkexec") if allow_pkexec else None
        tee_bin = shutil.which("tee") if allow_pkexec else None
        if allow_pkexec and (pkexec_bin or run_fn is not None):
            cmd = [pkexec_bin or "pkexec", tee_bin or "tee", str(node)]
            try:
                proc = runner(
                    cmd,
                    shell=False,
                    input=f"{raw_val}\n",
                    capture_output=True,
                    text=True,
                    timeout=30.0,
                    check=False,
                )
                if getattr(proc, "returncode", 1) == 0:
                    return {
                        "ok": True,
                        "enabled": target,
                        "backend": "linux_pkexec",
                        "node": str(node),
                        "message": f"CPU Boost turned {'ON' if target else 'OFF'}.",
                    }
                err_txt = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
                return {
                    "ok": False,
                    "enabled": None,
                    "backend": "linux_pkexec",
                    "node": str(node),
                    "message": f"Authorization cancelled or failed ({err_txt or 'exit != 0'}). {_LINUX_PERM_HINT}",
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "enabled": None,
                    "backend": "linux_pkexec",
                    "node": str(node),
                    "message": f"pkexec error: {exc}. {_LINUX_PERM_HINT}",
                }

        return {
            "ok": False,
            "enabled": None,
            "backend": "linux_sysfs",
            "node": str(node),
            "message": _LINUX_PERM_HINT,
        }

    if plat == "win32":
        powercfg = shutil.which("powercfg") or "powercfg"
        mode_val = _WINDOWS_PERFBOOST_ENABLE if target else _WINDOWS_PERFBOOST_DISABLE
        cmds = [
            [powercfg, "/SETACVALUEINDEX", "SCHEME_CURRENT", "SUB_PROCESSOR", "PERFBOOSTMODE", mode_val],
            [powercfg, "/SETDCVALUEINDEX", "SCHEME_CURRENT", "SUB_PROCESSOR", "PERFBOOSTMODE", mode_val],
            [powercfg, "/SETACTIVE", "SCHEME_CURRENT"],
        ]
        try:
            for cmd in cmds:
                proc = runner(
                    cmd,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if getattr(proc, "returncode", 1) != 0:
                    err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
                    return {
                        "ok": False,
                        "enabled": None,
                        "backend": "windows_powercfg",
                        "message": f"powercfg failed ({err or cmd[1]}). Try running as Administrator if blocked.",
                    }
            return {
                "ok": True,
                "enabled": target,
                "backend": "windows_powercfg",
                "mode_index": int(mode_val),
                "message": f"CPU Boost turned {'ON' if target else 'OFF'} (Windows powercfg).",
            }
        except FileNotFoundError:
            return {
                "ok": False,
                "enabled": None,
                "backend": "windows_powercfg",
                "message": "powercfg binary not found on PATH.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "enabled": None,
                "backend": "windows_powercfg",
                "message": f"powercfg error: {exc}",
            }

    return {
        "ok": False,
        "enabled": None,
        "backend": "unsupported",
        "message": "CPU Boost toggle is not directly controllable on macOS without third-party kernel tools.",
    }


def toggle_cpu_boost(
    state: str = "toggle",
    *,
    platform_override: Optional[str] = None,
    amd_path: Path = LINUX_AMD_BOOST_PATH,
    intel_path: Path = LINUX_INTEL_NO_TURBO_PATH,
    run_fn: Optional[Callable[..., Any]] = None,
    allow_pkexec: bool = True,
) -> dict[str, Any]:
    """Handle `state` in `{'on', 'off', 'toggle', 'status'}` cleanly."""
    act = (state or "toggle").strip().lower()
    if act in ("status", "get", "query", "check"):
        return get_cpu_boost_status(
            platform_override=platform_override,
            amd_path=amd_path,
            intel_path=intel_path,
            run_fn=run_fn,
        )
    if act in ("on", "enable", "enabled", "true", "1"):
        return set_cpu_boost(
            True,
            platform_override=platform_override,
            amd_path=amd_path,
            intel_path=intel_path,
            run_fn=run_fn,
            allow_pkexec=allow_pkexec,
        )
    if act in ("off", "disable", "disabled", "false", "0"):
        return set_cpu_boost(
            False,
            platform_override=platform_override,
            amd_path=amd_path,
            intel_path=intel_path,
            run_fn=run_fn,
            allow_pkexec=allow_pkexec,
        )
    # toggle
    cur = get_cpu_boost_status(
        platform_override=platform_override,
        amd_path=amd_path,
        intel_path=intel_path,
        run_fn=run_fn,
    )
    if not cur.get("ok") or cur.get("enabled") is None:
        return cur
    return set_cpu_boost(
        not bool(cur["enabled"]),
        platform_override=platform_override,
        amd_path=amd_path,
        intel_path=intel_path,
        run_fn=run_fn,
        allow_pkexec=allow_pkexec,
    )


__all__ = [
    "LINUX_AMD_BOOST_PATH",
    "LINUX_INTEL_NO_TURBO_PATH",
    "get_cpu_boost_status",
    "set_cpu_boost",
    "toggle_cpu_boost",
]
