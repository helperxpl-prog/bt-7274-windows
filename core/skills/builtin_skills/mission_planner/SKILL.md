---
name: mission_planner
display_name: Mission Planner
version: "1.0.0"
description: Break complex multi-step objectives into checkable Mission Control steps with retries, checkpoints, and Undo rollback.
platforms: ["win32", "linux"]
requires_binaries: []
app_classes: []
triggers: ["mission plan", "multi-step", "step by step plan", "break down this task", "plan this project", "roadmap", "mission control", "checklist"]
allowed_tools: ["list_available_skills", "load_skill", "create_skill", "undo_last_action", "get_system_thermals", "run_gaming_mode", "arduino_list_boards", "arduino_compile_and_upload", "capture_active_screen"]
priority: 55
requires_confirm: false
max_prompt_chars: 3000
enabled_by_default: true
---

# Instructions
1. Decompose complex objectives into **3–7 small, verifiable steps** suitable for **Mission Control** (`core/tasks/mission_control.py`).
2. For each step, clearly state:
   - Objective (short imperative title)
   - Tool or skill required (check `list_available_skills` / `load_skill` when specialized rules help)
   - Verification check proving completion
3. Flag any destructive, hardware-flashing, or irreversible step so the Pilot can pause/review before execution.
4. Keep rollback clean by pairing file/sketch/config changes with **Undo Ledger** checkpoints (`undo_last_action`).
5. Support Pause, Resume, and Cancel cleanly — stop immediately on a non-retryable failure instead of looping blindly.
