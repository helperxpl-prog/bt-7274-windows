---
name: code_debugger
display_name: Code Debugger
version: "1.0.0"
description: Root-cause-first debugging for Python, JS, C++, and tracebacks with minimal surgical diffs and Clipboard Copilot integration.
platforms: ["win32", "linux"]
requires_binaries: []
app_classes: ["vscode", "antigravity", "pycharm", "code", "neovim", "nvim", "zed", "cursor", "clion", "sublime"]
triggers: ["traceback", "stack trace", "exception", "typeerror", "attributeerror", "importerror", "keyerror", "syntaxerror", "debug", "segfault", "bug", "failing test", "compile error"]
allowed_tools: ["capture_active_screen", "undo_last_action", "get_system_thermals"]
priority: 75
requires_confirm: false
max_prompt_chars: 3000
enabled_by_default: true
---

# Instructions
1. Identify the exact root cause first from the traceback, failing line, or attached Clipboard Copilot snippet before proposing any edit.
2. Provide minimal, surgical diffs instead of rewriting whole files or introducing speculative refactors.
3. Trace the real execution path (imports, thread boundaries, platform guards, None/empty edge cases) before concluding a fix.
4. When the bug is visible on screen, use `capture_active_screen` or inspect the attached Point-to-Ask crop rather than guessing missing lines.
5. Call out any regression risk and suggest the smallest deterministic test command to verify the fix.
6. After mutating edits, remind the Pilot that `undo_last_action` is available to roll back cleanly.
