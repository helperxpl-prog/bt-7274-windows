"""
core/tools/arduino_sanity.py — Fast (<50ms) Pre-Flash Static Analyzer for `.ino` Sketches.

Checks:
  1. Missing `pinMode()` for pins used in `digitalWrite()` / `analogWrite()`
  2. Serial pin conflict (`D0`/`D1` or `0`/`1` used alongside `Serial.begin`)
  3. Blocking calls (`delay()`, `delayMicroseconds()`, `Serial.print*`) inside `attachInterrupt` ISRs
  4. Duplicate `#define` / `const int` pin assignments mapped to the same pin
  5. 3.3V board reminder when FQBN matches ESP32/ESP8266/RP2040/Nano 33 and code/comments mention 5V
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

_PIN_MODE_RE = re.compile(r"\bpinMode\s*\(\s*([A-Za-z0-9_]+)\s*,")
_WRITE_RE = re.compile(r"\b(?:digitalWrite|analogWrite)\s*\(\s*([A-Za-z0-9_]+)\s*,")
_SERIAL_BEGIN_RE = re.compile(r"\bSerial\d*\.begin\s*\(")
_DEFINE_PIN_RE = re.compile(r"^\s*#define\s+([A-Za-z_][A-Za-z0-9_]*)\s+((?:D|A)?\d+)\b", re.MULTILINE)
_CONST_PIN_RE = re.compile(
    r"\b(?:static\s+)?(?:constexpr|const)\s+(?:int|uint8_t|byte)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*((?:D|A)?\d+)\s*;",
)
_ISR_ATTACH_RE = re.compile(r"\battachInterrupt\s*\([^,]+,\s*([A-Za-z_][A-Za-z0-9_]*)\s*,")
_FUNC_HEADER_RE = r"\b(?:void|IRAM_ATTR\s+void)\s+{name}\s*\([^)]*\)\s*\{{"
_BLOCKING_IN_ISR_RE = re.compile(r"\b(delay\s*\(|delayMicroseconds\s*\(|Serial\d*\.print)")
_3V3_FQBN_RE = re.compile(r"(esp32|esp8266|rp2040|pico|nano_?33|mbed_nano|samd)", re.IGNORECASE)
_5V_MENTION_RE = re.compile(r"\b5\s*v(?:olt)?s?\b", re.IGNORECASE)

_PIN_NAME_HINT = re.compile(r"(pin|led|btn|button|relay|servo|motor|trig|echo|pwm|cs|clk|sda|scl|in|out|d\d+|a\d+)", re.IGNORECASE)


@dataclass
class SanityReport:
    blocking: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "blocking": self.blocking,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


def _strip_comments(code: str) -> str:
    # Remove block comments then line comments while preserving newlines
    no_block = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), code, flags=re.DOTALL)
    return re.sub(r"//.*", "", no_block)


def _extract_func_body(code: str, func_name: str) -> str:
    m = re.search(_FUNC_HEADER_RE.format(name=re.escape(func_name)), code)
    if not m:
        return ""
    brace_start = m.end() - 1
    depth = 0
    for i in range(brace_start, len(code)):
        ch = code[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return code[brace_start + 1 : i]
    return ""


def _normalize_pin_token(tok: str) -> str:
    t = tok.strip()
    if t.upper() in ("D0", "0", "RX"):
        return "0"
    if t.upper() in ("D1", "1", "TX"):
        return "1"
    if t.upper().startswith("D") and t[1:].isdigit():
        return t[1:]
    return t


def analyze_sketch(code: str, fqbn: Optional[str] = None) -> SanityReport:
    """Run static safety & correctness checks on an Arduino `.ino` sketch."""
    errors: list[str] = []
    warnings: list[str] = []
    raw_code = code or ""
    clean = _strip_comments(raw_code)

    # Collect #define / const int pin mappings
    pin_aliases: dict[str, str] = {}
    pin_to_names: dict[str, list[str]] = {}
    for m in list(_DEFINE_PIN_RE.finditer(clean)) + list(_CONST_PIN_RE.finditer(clean)):
        sym = m.group(1)
        val = _normalize_pin_token(m.group(2))
        pin_aliases[sym] = val
        # Track duplicate assignments for pin-like identifiers
        if _PIN_NAME_HINT.search(sym) or m.group(2).upper().startswith(("D", "A")):
            pin_to_names.setdefault(val, []).append(sym)

    # 4. Duplicate pin assignments
    for pin_val, names in pin_to_names.items():
        unique_names = list(dict.fromkeys(names))
        if len(unique_names) > 1:
            warnings.append(
                f"Duplicate pin assignment: {', '.join(unique_names)} are all mapped to pin {pin_val}."
            )

    # 1. Missing pinMode() for digitalWrite/analogWrite
    configured_pins = set(_PIN_MODE_RE.findall(clean))
    configured_resolved = {_normalize_pin_token(pin_aliases.get(p, p)) for p in configured_pins}
    written_pins = _WRITE_RE.findall(clean)
    seen_missing: set[str] = set()
    for wp in written_pins:
        resolved = _normalize_pin_token(pin_aliases.get(wp, wp))
        if wp not in configured_pins and resolved not in configured_resolved and wp not in seen_missing:
            seen_missing.add(wp)
            errors.append(f"Missing pinMode({wp}, OUTPUT) before writing to pin '{wp}'.")

    # 2. Serial pin conflict (D0/D1 used alongside Serial.begin)
    if _SERIAL_BEGIN_RE.search(clean):
        used_pins = configured_pins | set(written_pins)
        for p in used_pins:
            norm = _normalize_pin_token(pin_aliases.get(p, p))
            if norm in ("0", "1"):
                errors.append(
                    f"Serial pin conflict: pin '{p}' (D{norm}) is used while Serial.begin() is active."
                )

    # 3. Blocking calls inside attachInterrupt ISRs
    for isr_match in _ISR_ATTACH_RE.finditer(clean):
        isr_name = isr_match.group(1)
        body = _extract_func_body(clean, isr_name)
        if body:
            bad = _BLOCKING_IN_ISR_RE.findall(body)
            if bad:
                cleaned_bad = sorted({b.strip(" (") for b in bad})
                errors.append(
                    f"Blocking call(s) {', '.join(cleaned_bad)} detected inside ISR '{isr_name}'."
                )

    # 5. 3.3V board reminder when FQBN is 3.3V logic and 5V is referenced
    if fqbn and _3V3_FQBN_RE.search(fqbn) and _5V_MENTION_RE.search(raw_code):
        warnings.append(
            f"3.3V logic reminder: board '{fqbn}' is 3.3V-only, but sketch references 5V. Use a logic level shifter."
        )

    return SanityReport(
        blocking=bool(errors),
        errors=errors,
        warnings=warnings,
    )


__all__ = ["SanityReport", "analyze_sketch"]
