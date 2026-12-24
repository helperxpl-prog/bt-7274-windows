"""
core/qol — Quality-of-Life upgrades for BT-7274: Clipboard Copilot & Gaming Mode.
"""
from core.qol.clipboard_copilot import (
    DEFAULT_COPILOT_HOTKEY,
    MAX_CLIPBOARD_CHARS,
    ClipboardCopilot,
    CopilotResult,
    classify_clipboard,
    truncate_clipboard,
    wayland_shortcut_hint,
)
from core.qol.cpu_boost import get_cpu_boost_status, set_cpu_boost, toggle_cpu_boost
from core.qol.gaming_mode import (
    GPU_TEMP_WARN_C,
    NEVER_KILL_DENYLIST,
    SAFE_HOG_ALLOWLIST,
    VRAM_USAGE_WARN_PCT,
    get_system_thermals,
    parse_nvidia_smi_csv,
    run_gaming_mode,
    scan_ram_hogs,
)

__all__ = [
    "DEFAULT_COPILOT_HOTKEY",
    "GPU_TEMP_WARN_C",
    "MAX_CLIPBOARD_CHARS",
    "NEVER_KILL_DENYLIST",
    "SAFE_HOG_ALLOWLIST",
    "VRAM_USAGE_WARN_PCT",
    "ClipboardCopilot",
    "CopilotResult",
    "classify_clipboard",
    "get_cpu_boost_status",
    "get_system_thermals",
    "parse_nvidia_smi_csv",
    "run_gaming_mode",
    "scan_ram_hogs",
    "set_cpu_boost",
    "toggle_cpu_boost",
    "truncate_clipboard",
    "wayland_shortcut_hint",
]
