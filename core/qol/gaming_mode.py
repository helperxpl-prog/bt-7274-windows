"""
core/qol/gaming_mode.py — Safe RAM-hog scanner/killer & RTX 3050 Mobile / CPU thermal check.

Safety guarantees:
  - Strict `NEVER_KILL_DENYLIST` protects OS/compositor, GPU/audio drivers, active gaming
    stack, and BT-7274 itself (+ parent PID).
  - Strict `SAFE_HOG_ALLOWLIST` ensures only known idle background hogs are ever targeted.
  - `dry_run=True` is the default: zero `terminate()` / `kill()` calls during preview.
  - No BIOS/EC fan control writes.
  - Thermal checks use `nvidia-smi` (`shell=False`, timeout 2s) and Linux `k10temp`/`Tctl`.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from typing import Any, Callable, Iterable, Optional

import psutil

log = logging.getLogger("bt7274.qol.gaming_mode")

GPU_TEMP_WARN_C = 85.0
VRAM_USAGE_WARN_PCT = 90.0

# Hard never-kill denylist (lowercased process names)
NEVER_KILL_DENYLIST: frozenset[str] = frozenset(
    {
        # Windows OS / shell
        "explorer.exe",
        "dwm.exe",
        "csrss.exe",
        "svchost.exe",
        "wininit.exe",
        "services.exe",
        "lsass.exe",
        "smss.exe",
        "system",
        "system idle process",
        # Linux OS / compositor / audio / session
        "plasmashell",
        "kwin_wayland",
        "kwin_x11",
        "systemd",
        "dbus-daemon",
        "dbus-broker",
        "pipewire",
        "pipewire-pulse",
        "wireplumber",
        "pulseaudio",
        "xorg",
        "xwayland",
        "sddm",
        # Drivers / GPU
        "nvcontainer.exe",
        "nvidia-smi",
        "nvidia-persistenced",
        "nvidia-settings",
        # Active gaming & comms stack (user must explicitly opt in to kill)
        "steam",
        "steam.exe",
        "gamescope",
        "proton",
        "wine",
        "wine64",
        "wineserver",
        "roblox",
        "robloxplayerbeta.exe",
        "sober",
        "vesktop",
        "discord",
        "discord.exe",
        # BT-7274 itself
        "bt-7274",
        "bt-7274.exe",
    }
)

# Configurable safe allowlist of common idle background RAM hogs (lowercased)
SAFE_HOG_ALLOWLIST: frozenset[str] = frozenset(
    {
        "onedrive.exe",
        "adobeupdateservice.exe",
        "armsvc.exe",
        "jucheck.exe",
        "jusched.exe",
        "googleupdate.exe",
        "googlecrashhandler.exe",
        "googlecrashhandler64.exe",
        "edgeupdate.exe",
        "microsoftedgeupdate.exe",
        "searchindexer.exe",
        "teams.exe",
        "ms-teams.exe",
        "slack.exe",
        "slack",
        "spotifywebhelper.exe",
        "epicgameslauncher.exe",
        "epicwebhelper.exe",
        "battlenet.exe",
        "ubisoftconnect.exe",
        "upc.exe",
        "baloo_file_extractor",
        "baloo_file",
        "tracker-miner-fs-3",
        "tracker-extract-3",
        "chrome_crashpad_handler",
        "crashpad_handler",
        "firefox-esr-helper",
    }
)


def _is_denylisted(name: str, pid: int, protected_pids: set[int]) -> bool:
    if pid in protected_pids:
        return True
    low = (name or "").strip().lower()
    if not low:
        return True
    if low in NEVER_KILL_DENYLIST:
        return True
    if low.startswith("nvidia-"):
        return True
    if "bt-7274" in low or "bt7274" in low:
        return True
    return False


def _protected_pids() -> set[int]:
    pids = {os.getpid()}
    try:
        ppid = os.getppid()
        if ppid > 0:
            pids.add(ppid)
    except Exception:
        pass
    try:
        for child in psutil.Process(os.getpid()).children(recursive=True):
            pids.add(int(child.pid))
    except Exception:
        pass
    return pids


def _proc_rss_mb(proc: Any) -> float:
    try:
        info = getattr(proc, "info", None)
        if isinstance(info, dict) and info.get("memory_info") is not None:
            return round(float(info["memory_info"].rss) / (1024 * 1024), 2)
        mem = proc.memory_info()
        return round(float(mem.rss) / (1024 * 1024), 2)
    except Exception:
        return 0.0


def _proc_name(proc: Any) -> str:
    try:
        info = getattr(proc, "info", None)
        if isinstance(info, dict) and info.get("name"):
            return str(info["name"])
        return str(proc.name())
    except Exception:
        return ""


def _proc_pid(proc: Any) -> int:
    try:
        info = getattr(proc, "info", None)
        if isinstance(info, dict) and info.get("pid") is not None:
            return int(info["pid"])
        return int(proc.pid)
    except Exception:
        return -1


def scan_ram_hogs(
    *,
    allowlist: Optional[Iterable[str]] = None,
    min_mb: float = 0.0,
    process_iter_fn: Optional[Callable[[], Iterable[Any]]] = None,
    protected_pids: Optional[set[int]] = None,
) -> list[dict[str, Any]]:
    """Return safe background RAM-hog candidates sorted by descending RSS (MB)."""
    allowed = {x.strip().lower() for x in (allowlist if allowlist is not None else SAFE_HOG_ALLOWLIST) if x}
    protected = protected_pids if protected_pids is not None else _protected_pids()
    iterator = (
        process_iter_fn()
        if process_iter_fn is not None
        else psutil.process_iter(["pid", "name", "memory_info"])
    )

    candidates: list[dict[str, Any]] = []
    for proc in iterator:
        try:
            pid = _proc_pid(proc)
            name = _proc_name(proc)
            if pid <= 0 or _is_denylisted(name, pid, protected):
                continue
            low = name.strip().lower()
            if low not in allowed:
                continue
            ram_mb = _proc_rss_mb(proc)
            if ram_mb < min_mb:
                continue
            candidates.append(
                {
                    "pid": pid,
                    "name": name,
                    "ram_mb": ram_mb,
                    "_proc": proc,
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        except Exception:
            continue

    candidates.sort(key=lambda item: item["ram_mb"], reverse=True)
    return candidates


def run_gaming_mode(
    dry_run: bool = True,
    *,
    allowlist: Optional[Iterable[str]] = None,
    min_mb: float = 0.0,
    terminate_timeout: float = 2.0,
    process_iter_fn: Optional[Callable[[], Iterable[Any]]] = None,
    wait_procs_fn: Optional[Callable[..., tuple[list[Any], list[Any]]]] = None,
    protected_pids: Optional[set[int]] = None,
) -> dict[str, Any]:
    """Preview (`dry_run=True`) or safely terminate allowlisted background RAM hogs."""
    raw_candidates = scan_ram_hogs(
        allowlist=allowlist,
        min_mb=min_mb,
        process_iter_fn=process_iter_fn,
        protected_pids=protected_pids,
    )
    public_candidates = [
        {"pid": c["pid"], "name": c["name"], "ram_mb": c["ram_mb"]}
        for c in raw_candidates
    ]
    estimated_mb = round(sum(c["ram_mb"] for c in raw_candidates), 2)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "candidates": public_candidates,
            "terminated": [],
            "killed": [],
            "errors": [],
            "estimated_ram_freed_mb": estimated_mb,
            "summary": (
                f"Dry-run: {len(public_candidates)} safe candidate(s) found "
                f"(~{estimated_mb:.1f} MB). Zero processes terminated."
            ),
        }

    terminated: list[dict[str, Any]] = []
    killed: list[dict[str, Any]] = []
    errors: list[str] = []
    to_wait: list[Any] = []
    meta_by_pid: dict[int, dict[str, Any]] = {}

    for c in raw_candidates:
        proc = c["_proc"]
        pid = c["pid"]
        name = c["name"]
        try:
            proc.terminate()
            to_wait.append(proc)
            meta_by_pid[pid] = {"pid": pid, "name": name, "ram_mb": c["ram_mb"]}
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except psutil.AccessDenied:
            errors.append(f"AccessDenied terminating {name} (PID {pid})")
        except Exception as exc:
            errors.append(f"Error terminating {name} (PID {pid}): {exc}")

    if to_wait:
        waiter = wait_procs_fn or psutil.wait_procs
        gone, alive = waiter(to_wait, timeout=terminate_timeout)
        for p in gone:
            p_pid = _proc_pid(p)
            terminated.append(meta_by_pid.get(p_pid, {"pid": p_pid, "name": _proc_name(p), "ram_mb": 0.0}))
        for p in alive:
            p_pid = _proc_pid(p)
            meta = meta_by_pid.get(p_pid, {"pid": p_pid, "name": _proc_name(p), "ram_mb": 0.0})
            try:
                p.kill()
                killed.append(meta)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                terminated.append(meta)
            except psutil.AccessDenied:
                errors.append(f"AccessDenied killing straggler {meta['name']} (PID {p_pid})")
            except Exception as exc:
                errors.append(f"Error killing straggler {meta['name']} (PID {p_pid}): {exc}")

    freed_mb = round(sum(x.get("ram_mb", 0.0) for x in terminated + killed), 2)
    undo_entry_id: Optional[str] = None
    if terminated or killed:
        try:
            from core.undo.ledger import get_default_ledger

            relaunch_records: list[dict[str, Any]] = []
            seen_pids = {x.get("pid") for x in (terminated + killed)}
            for c in raw_candidates:
                if c["pid"] not in seen_pids:
                    continue
                proc = c["_proc"]
                exe_p = ""
                cmdline: list[str] = []
                try:
                    exe_p = str(proc.exe() or "")
                except Exception:
                    pass
                try:
                    cmdline = list(proc.cmdline() or [])
                except Exception:
                    pass
                relaunch_records.append(
                    {"name": c["name"], "exe_path": exe_p, "cmdline": cmdline}
                )
            undo_entry_id = get_default_ledger().record_before_action(
                "gaming_mode_kill",
                "gaming_mode",
                {"processes": relaunch_records},
            )
        except Exception:
            pass
    return {
        "ok": True,
        "dry_run": False,
        "candidates": public_candidates,
        "terminated": terminated,
        "killed": killed,
        "errors": errors,
        "estimated_ram_freed_mb": freed_mb,
        "undo_entry_id": undo_entry_id,
        "summary": (
            f"Gaming Mode complete: terminated {len(terminated)}, force-killed {len(killed)} "
            f"(~{freed_mb:.1f} MB freed)."
        ),
    }


def parse_nvidia_smi_csv(csv_text: str) -> Optional[dict[str, Any]]:
    """Parse `nvidia-smi --query-gpu=name,temperature.gpu,memory.used,memory.total,utilization.gpu --format=csv,noheader,nounits`."""
    line = (csv_text or "").strip().splitlines()
    if not line:
        return None
    parts = [p.strip() for p in line[0].split(",")]
    if len(parts) < 5:
        return None
    try:
        name = parts[0]
        temp_c = float(parts[1])
        vram_used_mb = float(parts[2])
        vram_total_mb = float(parts[3])
        util_pct = float(parts[4])
        vram_pct = round((vram_used_mb / vram_total_mb) * 100.0, 1) if vram_total_mb > 0 else 0.0
        return {
            "name": name,
            "temp_c": temp_c,
            "vram_used_mb": vram_used_mb,
            "vram_total_mb": vram_total_mb,
            "vram_used_pct": vram_pct,
            "utilization_pct": util_pct,
        }
    except ValueError:
        return None


def _read_linux_cpu_temp() -> tuple[Optional[float], Optional[str]]:
    if not sys.platform.startswith("linux"):
        return None, None
    try:
        temps = psutil.sensors_temperatures()
    except Exception:
        return None, None
    if not temps:
        return None, None

    # Prefer AMD Ryzen k10temp / Tctl first, then common CPU sensors
    if "k10temp" in temps and temps["k10temp"]:
        for entry in temps["k10temp"]:
            if (entry.label or "").lower() == "tctl":
                return float(entry.current), "k10temp/Tctl"
        return float(temps["k10temp"][0].current), "k10temp"

    for key in ("zenpower", "coretemp", "cpu_thermal", "acpitz"):
        if key in temps and temps[key]:
            return float(temps[key][0].current), key
    return None, None


def get_system_thermals(
    *,
    nvidia_smi_path: Optional[str] = None,
    run_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Query GPU (nvidia-smi) and Linux CPU package thermals safely without EC/BIOS writes."""
    warnings: list[str] = []
    gpu_info: Optional[dict[str, Any]] = None
    smi_bin = nvidia_smi_path if nvidia_smi_path is not None else shutil.which("nvidia-smi")

    if smi_bin:
        runner = run_fn or subprocess.run
        try:
            proc = runner(
                [
                    smi_bin,
                    "--query-gpu=name,temperature.gpu,memory.used,memory.total,utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                shell=False,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if getattr(proc, "returncode", 1) == 0:
                gpu_info = parse_nvidia_smi_csv(getattr(proc, "stdout", "") or "")
                if gpu_info is None:
                    warnings.append("Could not parse nvidia-smi CSV output.")
            else:
                warnings.append(f"nvidia-smi exited with code {getattr(proc, 'returncode', -1)}.")
        except FileNotFoundError:
            warnings.append("nvidia-smi not found.")
        except subprocess.TimeoutExpired:
            warnings.append("nvidia-smi timed out after 2s.")
        except Exception as exc:
            warnings.append(f"nvidia-smi query failed: {exc}")
    else:
        warnings.append("nvidia-smi unavailable; GPU thermals skipped.")

    if gpu_info:
        if gpu_info["temp_c"] >= GPU_TEMP_WARN_C:
            warnings.append(
                f"HIGH GPU TEMP: {gpu_info['name']} at {gpu_info['temp_c']:.0f}°C (>= {GPU_TEMP_WARN_C:.0f}°C)."
            )
        if gpu_info["vram_used_pct"] >= VRAM_USAGE_WARN_PCT:
            warnings.append(
                f"HIGH VRAM USAGE: {gpu_info['vram_used_mb']:.0f}/{gpu_info['vram_total_mb']:.0f} MB "
                f"({gpu_info['vram_used_pct']:.1f}% >= {VRAM_USAGE_WARN_PCT:.0f}%)."
            )

    cpu_temp_c, cpu_sensor = _read_linux_cpu_temp()

    summary_parts: list[str] = []
    if gpu_info:
        summary_parts.append(
            f"{gpu_info['name']}: {gpu_info['temp_c']:.0f}°C, "
            f"VRAM {gpu_info['vram_used_mb']:.0f}/{gpu_info['vram_total_mb']:.0f} MB "
            f"({gpu_info['vram_used_pct']:.1f}%), util {gpu_info['utilization_pct']:.0f}%"
        )
    else:
        summary_parts.append("GPU: unavailable")
    if cpu_temp_c is not None:
        summary_parts.append(f"CPU ({cpu_sensor}): {cpu_temp_c:.1f}°C")
    else:
        summary_parts.append("CPU temp: unavailable")

    return {
        "ok": True,
        "gpu": gpu_info,
        "cpu_temp_c": cpu_temp_c,
        "cpu_sensor": cpu_sensor,
        "warnings": warnings,
        "summary": " | ".join(summary_parts),
    }


__all__ = [
    "GPU_TEMP_WARN_C",
    "NEVER_KILL_DENYLIST",
    "SAFE_HOG_ALLOWLIST",
    "VRAM_USAGE_WARN_PCT",
    "get_system_thermals",
    "parse_nvidia_smi_csv",
    "run_gaming_mode",
    "scan_ram_hogs",
]
