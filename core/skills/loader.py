"""
core/skills/loader.py — Frontmatter parser, strict schema validation,
path-traversal guards, platform/binary probes, and PyInstaller resource resolver.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from core.skills.models import SkillMetadata, SkillPackage, SkillStatus

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover - fallback parser handles minimal YAML
    yaml = None

log = logging.getLogger("bt7274.skills.loader")

SKILL_NAME_RE = re.compile(r"^[a-z0-9_]{2,48}$")
MAX_PROMPT_CHARS_HARD_CAP = 6000
DEFAULT_MAX_PROMPT_CHARS = 3000
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def get_builtin_skills_dir() -> Path:
    """Resolve built-in skills directory in both source checkout and PyInstaller frozen builds."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cand = Path(meipass) / "core" / "skills" / "builtin_skills"
            if cand.exists():
                return cand
        exe_cand = Path(sys.executable).resolve().parent / "core" / "skills" / "builtin_skills"
        if exe_cand.exists():
            return exe_cand
        if meipass:
            return Path(meipass) / "core" / "skills" / "builtin_skills"
        return exe_cand
    return Path(__file__).resolve().parent / "builtin_skills"


def is_portable_mode(argv: Optional[Sequence[str]] = None) -> bool:
    args = list(argv) if argv is not None else list(sys.argv)
    if "--portable" in args:
        return True
    try:
        app_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent.parent
        return (app_dir / "portable.flag").is_file()
    except Exception:
        return False


def get_user_skills_dir(argv: Optional[Sequence[str]] = None) -> Path:
    """Return the writable external user skills directory (persists across rebuilds/updates)."""
    if is_portable_mode(argv):
        app_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent.parent
        d = app_dir / "skills_user"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming"))
        d = base / "BT-7274" / "skills"
    elif sys.platform == "darwin":
        d = Path.home() / "Library" / "Application Support" / "BT-7274" / "skills"
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
        d = base / "bt7274" / "skills"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_skills_settings_path() -> Path:
    """Path to BT-7274's settings.json storing skill overrides (outside bundle)."""
    from core.paths import get_user_config_dir

    return get_user_config_dir() / "settings.json"


def _default_binary_probe(bin_name: str) -> Optional[str]:
    """Locate a required binary using shutil.which plus known BT-7274 tool paths."""
    found = shutil.which(bin_name)
    if found:
        return found
    low = (bin_name or "").strip().lower()
    if low == "arduino-cli":
        try:
            from core.tools.arduino_tool import find_arduino_cli

            return find_arduino_cli()
        except Exception:
            return None
    if low == "nvidia-smi" and sys.platform == "win32":
        for cand in (
            Path(r"C:\Windows\System32\nvidia-smi.exe"),
            Path(r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"),
        ):
            if cand.is_file():
                return str(cand)
    return None


def _parse_yaml_fallback(raw_fm: str) -> dict[str, Any]:
    """Minimal safe YAML subset parser used only if PyYAML is unavailable."""
    import ast

    out: dict[str, Any] = {}
    for line in raw_fm.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if ":" not in s:
            raise ValueError(f"Malformed frontmatter line: {line!r}")
        key, val = s.split(":", 1)
        key = key.strip()
        val = val.strip()
        if not val:
            out[key] = ""
        elif val.lower() == "true":
            out[key] = True
        elif val.lower() == "false":
            out[key] = False
        elif val.startswith("[") and val.endswith("]"):
            out[key] = ast.literal_eval(val)
        elif val.isdigit():
            out[key] = int(val)
        else:
            out[key] = val.strip('"').strip("'")
    return out


def parse_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    """Split SKILL.md into `(metadata_dict, markdown_body)`."""
    m = _FRONTMATTER_RE.match(raw_text or "")
    if not m:
        raise ValueError("Missing or malformed YAML frontmatter (`--- ... ---`).")
    raw_fm = m.group(1)
    body = (raw_text[m.end():] or "").strip()

    if yaml is not None:
        try:
            data = yaml.safe_load(raw_fm)
        except Exception as exc:
            raise ValueError(f"Invalid YAML frontmatter: {exc}") from exc
    else:
        try:
            data = _parse_yaml_fallback(raw_fm)
        except Exception as exc:
            raise ValueError(f"Invalid frontmatter: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("YAML frontmatter must be a mapping/object.")
    return data, body


def _as_str_tuple(val: Any, field_name: str, *, lower: bool = False) -> tuple[str, ...]:
    if val is None or val == "":
        return ()
    if not isinstance(val, (list, tuple)):
        raise ValueError(f"Field '{field_name}' must be a list of strings.")
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            raise ValueError(f"Field '{field_name}' entries must be strings.")
        s = item.strip()
        if not s:
            continue
        out.append(s.lower() if lower else s)
    return tuple(out)


def _normalize_platform(plat: str) -> str:
    p = (plat or "").strip().lower()
    if p.startswith("win"):
        return "win32"
    if p.startswith("linux"):
        return "linux"
    if p.startswith("darwin") or p.startswith("mac"):
        return "darwin"
    return p


def _make_invalid(
    skill_md: Path,
    source: str,
    reason: str,
    fallback_name: str = "invalid_skill",
) -> SkillPackage:
    safe_name = fallback_name if SKILL_NAME_RE.match(fallback_name) else "invalid_skill"
    meta = SkillMetadata(name=safe_name, display_name=fallback_name, description="")
    return SkillPackage(
        metadata=meta,
        instructions="",
        skill_dir=skill_md.parent,
        skill_md_path=skill_md,
        source=source,
        status=SkillStatus.INVALID,
        enabled=False,
        error=reason,
    )


def load_skill_file(
    skill_md_path: Path,
    *,
    skills_root: Path,
    source: str = "builtin",
    known_tools: Optional[set[str]] = None,
    platform_name: Optional[str] = None,
    binary_probe: Optional[Callable[[str], Optional[str]]] = None,
    allow_custom_scripts: bool = False,
) -> SkillPackage:
    """Safely load, validate, and probe a single `<slug>/SKILL.md` package."""
    fallback_name = skill_md_path.parent.name
    try:
        root_resolved = skills_root.resolve()
        resolved = skill_md_path.resolve()
    except Exception as exc:
        return _make_invalid(skill_md_path, source, f"Failed to resolve path: {exc}", fallback_name)

    if not resolved.is_relative_to(root_resolved):
        return _make_invalid(
            skill_md_path,
            source,
            f"Path traversal blocked: '{resolved}' escapes skills root '{root_resolved}'.",
            fallback_name,
        )

    if not resolved.is_file():
        return _make_invalid(skill_md_path, source, "SKILL.md file not found.", fallback_name)

    try:
        raw_text = resolved.read_text(encoding="utf-8")
    except Exception as exc:
        return _make_invalid(skill_md_path, source, f"Could not read SKILL.md: {exc}", fallback_name)

    try:
        data, body = parse_frontmatter(raw_text)
    except ValueError as exc:
        return _make_invalid(skill_md_path, source, str(exc), fallback_name)

    # Strict identifier validation
    raw_name = str(data.get("name") or "").strip()
    if not SKILL_NAME_RE.match(raw_name):
        return _make_invalid(
            skill_md_path,
            source,
            f"Invalid skill name '{raw_name}'. Must match ^[a-z0-9_]{{2,48}}$ (no spaces, dots, or slashes).",
            fallback_name,
        )

    try:
        display_name = str(data.get("display_name") or raw_name.replace("_", " ").title()).strip()
        version = str(data.get("version") or "1.0.0").strip()
        description = str(data.get("description") or "").strip()
        if not description:
            raise ValueError("Field 'description' is required and cannot be empty.")

        platforms_raw = _as_str_tuple(data.get("platforms", ["win32", "linux"]), "platforms", lower=True)
        platforms = tuple(_normalize_platform(p) for p in platforms_raw) or ("win32", "linux")
        requires_binaries = _as_str_tuple(data.get("requires_binaries", []), "requires_binaries")
        app_classes = _as_str_tuple(data.get("app_classes", []), "app_classes", lower=True)
        triggers = _as_str_tuple(data.get("triggers", []), "triggers", lower=True)
        allowed_tools = _as_str_tuple(data.get("allowed_tools", []), "allowed_tools")

        priority = int(data.get("priority", 50))
        requires_confirm = bool(data.get("requires_confirm", False))
        enabled_by_default = bool(data.get("enabled_by_default", True))

        max_prompt_chars = int(data.get("max_prompt_chars", DEFAULT_MAX_PROMPT_CHARS))
        if max_prompt_chars < 100:
            raise ValueError("Field 'max_prompt_chars' must be >= 100.")
        if max_prompt_chars > MAX_PROMPT_CHARS_HARD_CAP:
            raise ValueError(
                f"Field 'max_prompt_chars' ({max_prompt_chars}) exceeds hard ceiling ({MAX_PROMPT_CHARS_HARD_CAP})."
            )
    except Exception as exc:
        return _make_invalid(skill_md_path, source, str(exc), raw_name)

    if len(body) > max_prompt_chars:
        return _make_invalid(
            skill_md_path,
            source,
            f"Skill body ({len(body)} chars) exceeds max_prompt_chars ({max_prompt_chars}).",
            raw_name,
        )

    warnings: list[str] = []
    if known_tools is not None:
        unknown = [t for t in allowed_tools if t not in known_tools]
        if unknown:
            warnings.append(f"Unknown allowed_tools (ignored at runtime): {', '.join(unknown)}")

    # Detect custom Python scripts in user skill folders (never imported/executed by default)
    has_scripts = False
    scripts_blocked = False
    try:
        py_files = [p for p in resolved.parent.rglob("*.py") if p.is_file()]
        if py_files:
            has_scripts = True
            if source != "builtin" and not allow_custom_scripts:
                scripts_blocked = True
                warnings.append(
                    f"Custom script(s) detected ({', '.join(p.name for p in py_files[:3])}) "
                    "and blocked because allow_custom_skill_scripts is false."
                )
    except OSError:
        pass

    meta = SkillMetadata(
        name=raw_name,
        display_name=display_name,
        version=version,
        description=description,
        platforms=platforms,
        requires_binaries=requires_binaries,
        app_classes=app_classes,
        triggers=triggers,
        allowed_tools=allowed_tools,
        priority=priority,
        requires_confirm=requires_confirm,
        max_prompt_chars=max_prompt_chars,
        enabled_by_default=enabled_by_default,
    )

    # Platform & binary checks
    cur_plat = _normalize_platform(platform_name or sys.platform)
    status = SkillStatus.READY
    missing_bins: list[str] = []
    error = ""

    if cur_plat not in platforms:
        status = SkillStatus.OS_NA
        error = f"Unsupported on {cur_plat} (requires {', '.join(platforms)})."
    else:
        probe = binary_probe or _default_binary_probe
        for b in requires_binaries:
            if not probe(b):
                missing_bins.append(b)
        if missing_bins:
            status = SkillStatus.MISSING_BIN
            error = f"Missing required binary: {', '.join(missing_bins)}."

    return SkillPackage(
        metadata=meta,
        instructions=body,
        skill_dir=resolved.parent,
        skill_md_path=resolved,
        source=source,
        status=status,
        enabled=enabled_by_default,
        error=error,
        warnings=warnings,
        missing_binaries=missing_bins,
        has_scripts=has_scripts,
        scripts_blocked=scripts_blocked,
    )


def get_known_tool_names() -> set[str]:
    """Return canonical tool names from `core.tools.schemas`."""
    try:
        from core.tools.schemas import TOOL_SCHEMAS

        return set(TOOL_SCHEMAS.keys())
    except Exception:
        return set()


__all__ = [
    "DEFAULT_MAX_PROMPT_CHARS",
    "MAX_PROMPT_CHARS_HARD_CAP",
    "SKILL_NAME_RE",
    "get_builtin_skills_dir",
    "get_known_tool_names",
    "get_skills_settings_path",
    "get_user_skills_dir",
    "is_portable_mode",
    "load_skill_file",
    "parse_frontmatter",
]
