---
name: arduino_builder
display_name: Arduino Builder
version: "1.0.0"
description: Write, statically verify, compile, and optionally upload Arduino sketches using arduino-cli with a 3-attempt self-correction loop.
platforms: ["win32", "linux"]
requires_binaries: ["arduino-cli"]
app_classes: ["arduino", "vscode", "antigravity", "code"]
triggers: ["arduino", "sketch", ".ino", "esp32", "esp8266", "rp2040", "uno", "nano", "pinmode", "sensor", "compile sketch", "upload sketch"]
allowed_tools: ["arduino_list_boards", "arduino_compile_and_upload", "undo_last_action"]
priority: 80
requires_confirm: false
max_prompt_chars: 3000
enabled_by_default: true
---

# Instructions
1. Always inspect connected boards via `arduino_list_boards` before assuming a serial port or FQBN.
2. Run the Pre-Flash Hardware Sanity Gate before any upload and surface blocking errors (missing `pinMode()`, `D0`/`D1` serial conflict, `delay()` or `Serial.print` inside ISRs, duplicate pin assignments) clearly.
3. On compile failures, read the structured `stderr` line numbers and fix the sketch in place via the 3-attempt self-correction loop. Never guess blindly or repeat the same broken code.
4. Keep sketches strictly inside the managed sketches directory (`<sketches_root>/<sketch_name>/<sketch_name>.ino`); never dump loose `.ino` files elsewhere.
5. Only pass `upload=true` when a valid port and FQBN are confirmed and the Pilot actually asked to flash the board.
6. Include concise wiring/pinout notes and explicitly warn about logic-level mismatches (AVR 5V boards like Uno/Nano vs 3.3V boards like ESP32/ESP8266/RP2040/Nano 33).
7. Remind the Pilot that `undo_last_action` can restore the previous version of a sketch if a change regresses behavior.
