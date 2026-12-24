"""
core/skills/creator.py — Safe `create_skill`, `update_skill`, `validate_skill`,
and template scaffolding backed by the Undo Ledger.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

from core.skills.loader import (
    DEFAULT_MAX_PROMPT_CHARS,
    MAX_PROMPT_CHARS_HARD_CAP,
    SKILL_NAME_RE,
    load_skill_file,
)
from core.skills.models import SkillPackage, SkillStatus
from core.skills.registry import SkillRegistry, get_default_registry


def _render_skill_md(
    *,
    name: str,
    display_name: str,
    description: str,
    triggers: list[str],
    instructions: str,
    allowed_tools: Optional[list[str]] = None,
    platforms: Optional[list[str]] = None,
    requires_binaries: Optional[list[str]] = None,
    app_classes: Optional[list[str]] = None,
    version: str = "1.0.0",
    priority: int = 50,
    requires_confirm: bool = False,
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
    enabled_by_default: bool = True,
) -> str:
    # JSON arrays are valid YAML flow sequences and eliminate injection/quoting bugs.
    fm_lines = [
        "---",
        f"name: {name}",
        f"display_name: {json.dumps(display_name, ensure_ascii=False)}",
        f"version: {json.dumps(version, ensure_ascii=False)}",
        f"description: {json.dumps(description, ensure_ascii=False)}",
        f"platforms: {json.dumps(platforms or ['win32', 'linux'])}",
        f"requires_binaries: {json.dumps(requires_binaries or [])}",
        f"app_classes: {json.dumps(app_classes or [])}",
        f"triggers: {json.dumps(triggers or [])}",
        f"allowed_tools: {json.dumps(allowed_tools or [])}",
        f"priority: {int(priority)}",
        f"requires_confirm: {'true' if requires_confirm else 'false'}",
        f"max_prompt_chars: {int(max_prompt_chars)}",
        f"enabled_by_default: {'true' if enabled_by_default else 'false'}",
        "---",
        "",
        instructions.strip(),
        "",
    ]
    return "\n".join(fm_lines)


def _atomic_write_text(dest: Path, text: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".bt_skill_", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def validate_skill_path(skill_md_path: Path, *, skills_root: Path) -> SkillPackage:
    return load_skill_file(skill_md_path, skills_root=skills_root, source="user")


def create_skill(
    *,
    name: str,
    display_name: str,
    description: str,
    triggers: list[str],
    instructions: str,
    allowed_tools: Optional[list[str]] = None,
    platforms: Optional[list[str]] = None,
    requires_binaries: Optional[list[str]] = None,
    app_classes: Optional[list[str]] = None,
    priority: int = 50,
    requires_confirm: bool = False,
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
    overwrite: bool = False,
    registry: Optional[SkillRegistry] = None,
    ledger: Any = None,
) -> dict[str, Any]:
    """Validate and write a user SKILL.md into the writable user skills folder, record Undo, and hot-reload."""
    clean_name = (name or "").strip()
    if not SKILL_NAME_RE.match(clean_name):
        return {
            "ok": False,
            "error": f"Invalid skill name '{clean_name}'. Must match ^[a-z0-9_]{{2,48}}$.",
        }
    if not (description or "").strip():
        return {"ok": False, "error": "Skill description cannot be empty."}
    if not (instructions or "").strip():
        return {"ok": False, "error": "Skill instructions cannot be empty."}
    if max_prompt_chars > MAX_PROMPT_CHARS_HARD_CAP or len(instructions.strip()) > max_prompt_chars:
        return {
            "ok": False,
            "error": f"Instructions exceed max_prompt_chars ({min(max_prompt_chars, MAX_PROMPT_CHARS_HARD_CAP)}).",
        }

    reg = registry or get_default_registry()
    user_root = reg.user_dir.resolve()
    user_root.mkdir(parents=True, exist_ok=True)
    target_dir = (user_root / clean_name).resolve()
    target_md = (target_dir / "SKILL.md").resolve()

    if not target_md.is_relative_to(user_root):
        return {"ok": False, "error": "Path traversal blocked."}
    if target_md.exists() and not overwrite:
        return {"ok": False, "error": f"User skill '{clean_name}' already exists."}

    content = _render_skill_md(
        name=clean_name,
        display_name=(display_name or clean_name.replace("_", " ").title()).strip(),
        description=description.strip(),
        triggers=[str(t).strip() for t in (triggers or []) if str(t).strip()],
        instructions=instructions,
        allowed_tools=[str(t).strip() for t in (allowed_tools or []) if str(t).strip()],
        platforms=[str(p).strip() for p in (platforms or ["win32", "linux"]) if str(p).strip()],
        requires_binaries=[str(b).strip() for b in (requires_binaries or []) if str(b).strip()],
        app_classes=[str(a).strip() for a in (app_classes or []) if str(a).strip()],
        priority=priority,
        requires_confirm=requires_confirm,
        max_prompt_chars=max_prompt_chars,
    )

    # Record pre-change snapshot in Undo Ledger before writing
    undo_entry_id: Optional[str] = None
    try:
        active_ledger = ledger
        if active_ledger is None:
            from core.undo.ledger import get_default_ledger

            active_ledger = get_default_ledger()
        undo_entry_id = active_ledger.record_before_action(
            "file_write",
            str(target_md),
            {"allowed_roots": [str(user_root)], "reason": f"create_skill:{clean_name}"},
        )
    except Exception:
        undo_entry_id = None

    _atomic_write_text(target_md, content)

    # Validate written file before keeping it
    pkg = load_skill_file(target_md, skills_root=user_root, source="user")
    if pkg.status == SkillStatus.INVALID:
        return {"ok": False, "error": f"Validation failed: {pkg.error}", "path": str(target_md)}

    reg.reload()
    reloaded = reg.get(clean_name)
    return {
        "ok": True,
        "name": clean_name,
        "path": str(target_md),
        "source": reloaded.source if reloaded else "user",
        "status": reloaded.display_status if reloaded else pkg.display_status,
        "undo_entry_id": undo_entry_id,
    }


def update_skill(
    *,
    name: str,
    display_name: str,
    description: str,
    triggers: list[str],
    instructions: str,
    allowed_tools: Optional[list[str]] = None,
    platforms: Optional[list[str]] = None,
    requires_binaries: Optional[list[str]] = None,
    app_classes: Optional[list[str]] = None,
    priority: int = 50,
    requires_confirm: bool = False,
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
    registry: Optional[SkillRegistry] = None,
    ledger: Any = None,
) -> dict[str, Any]:
    return create_skill(
        name=name,
        display_name=display_name,
        description=description,
        triggers=triggers,
        instructions=instructions,
        allowed_tools=allowed_tools,
        platforms=platforms,
        requires_binaries=requires_binaries,
        app_classes=app_classes,
        priority=priority,
        requires_confirm=requires_confirm,
        max_prompt_chars=max_prompt_chars,
        overwrite=True,
        registry=registry,
        ledger=ledger,
    )


def scaffold_skill_template(
    slug: str = "custom_skill",
    *,
    registry: Optional[SkillRegistry] = None,
) -> dict[str, Any]:
    """Create a starter SKILL.md template in the user skills folder without clobbering existing ones."""
    reg = registry or get_default_registry()
    base = slug if SKILL_NAME_RE.match(slug) else "custom_skill"
    candidate = base
    idx = 2
    while (reg.user_dir / candidate / "SKILL.md").exists():
        candidate = f"{base}_{idx}"
        idx += 1
    return create_skill(
        name=candidate,
        display_name=candidate.replace("_", " ").title(),
        description="Describe when BT-7274 should activate this custom skill.",
        triggers=[candidate.replace("_", " ")],
        instructions=(
            "# Instructions\n"
            "1. State the exact behavior, tone, or checklist BT-7274 should follow.\n"
            "2. Keep responses concise and grounded in verified tool output.\n"
        ),
        allowed_tools=[],
        platforms=["win32", "linux"],
        registry=reg,
    )


__all__ = [
    "create_skill",
    "scaffold_skill_template",
    "update_skill",
    "validate_skill_path",
]
