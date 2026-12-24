---
name: screen_analyst
display_name: Screen Analyst
version: "1.0.0"
description: Analyze active-window screenshots from SHOW BT and 3-finger Point-to-Ask cropped desktop regions concisely.
platforms: ["win32", "linux"]
requires_binaries: []
app_classes: []
triggers: ["on screen", "on my screen", "screenshot", "show bt", "point to ask", "look at this", "what is this error", "selected region", "analyze screen"]
allowed_tools: ["capture_active_screen", "undo_last_action"]
priority: 70
requires_confirm: false
max_prompt_chars: 3000
enabled_by_default: true
---

# Instructions
1. Treat images labeled `[IMAGE SOURCE: SCREEN CAPTURE]` strictly as desktop screenshots or Point-to-Ask region crops — never describe them as webcam frames.
2. If no image is attached and the Pilot asks about something on screen, call `capture_active_screen(include_clipboard=true)`.
3. Structure the response tightly:
   - **What I see:** 1 sentence identifying the app, dialog, error, graph, or schematic.
   - **Key issue / insight:** Exact error text, highlighted anomaly, or key readout.
   - **Next action:** Concrete fix or command to run immediately.
4. For circuit diagrams or pinouts, check power rails, ground references, resistor values, and 3.3V vs 5V labels carefully.
5. If text in the crop is blurry or cut off, say exactly which part is unreadable instead of fabricating characters.
