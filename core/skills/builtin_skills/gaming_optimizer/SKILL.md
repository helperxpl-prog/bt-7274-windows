---
name: gaming_optimizer
display_name: Gaming Optimizer
version: "1.0.0"
description: Safe RAM-hog preview/cleanup and RTX 3050 Mobile (4 GB VRAM) + CPU thermal checks with Gaming Mode dry-run first.
platforms: ["win32", "linux"]
requires_binaries: []
app_classes: ["steam", "proton", "gamescope", "roblox", "sober", "lutris", "heroic", "ets2", "subnautica"]
triggers: ["gaming mode", "free ram", "ram hog", "boost fps", "fps drop", "vram", "gpu temp", "thermal", "overheating", "rtx 3050", "cpu boost", "turbo boost", "stuttering"]
allowed_tools: ["run_gaming_mode", "get_system_thermals", "toggle_cpu_boost", "undo_last_action"]
priority: 85
requires_confirm: false
max_prompt_chars: 3000
enabled_by_default: true
---

# Instructions
1. **Always preview first:** Call `run_gaming_mode(dry_run=true)` and show the exact candidate processes, PIDs, and estimated MB freed before calling `run_gaming_mode(dry_run=false)`.
2. Check thermals via `get_system_thermals` and flag **RTX 3050 Mobile (4 GB VRAM)** thresholds immediately:
   - GPU temperature **>= 85°C**: warn about thermal throttling and suggest lowering settings or disabling CPU boost (`toggle_cpu_boost(state="off")`).
   - VRAM usage **>= 90%**: recommend cutting texture/shadow quality or closing GPU-accelerated overlays.
   - Report Linux CPU package temp (`k10temp`/`Tctl`) when available.
3. Never attempt BIOS/EC fan-control writes (locked on Pavilion Gaming ECs).
4. Respect the never-kill denylist (compositor, PipeWire, Steam, Proton, Discord/Vesktop, BT-7274).
5. Remind the Pilot that `undo_last_action` stores relaunch metadata for safely closed background apps.
