"""
core/skills/runtime.py — Progressive Disclosure Prompt Builder,
Scoped Tool Filter, Confirmation Gate, and `load_skill` Runtime Helpers.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Iterable, Optional

from core.skills.models import SkillPackage, SkillRuntimeContext
from core.skills.registry import SkillRegistry, get_default_registry
from core.skills.router import MAX_STACKED_SKILLS, route_skills

log = logging.getLogger("bt7274.skills.runtime")

ALWAYS_SAFE_CORE_TOOLS: frozenset[str] = frozenset(
    {
        "list_available_skills",
        "load_skill",
        "undo_last_action",
    }
)


def build_skill_catalog(skills: Iterable[SkillPackage]) -> str:
    """Build the compact 1-line-per-skill catalog injected on idle & active turns."""
    lines = [s.catalog_line() for s in skills if s.is_usable]
    if not lines:
        return ""
    return (
        "[AVAILABLE SKILLS — call `load_skill(skill_name)` if one becomes relevant]\n"
        + "\n".join(lines)
    )


def build_active_instructions(active_skills: Iterable[SkillPackage]) -> str:
    """Inject full Markdown instructions strictly capped by each skill's `max_prompt_chars`."""
    blocks: list[str] = []
    for skill in active_skills:
        body = skill.instructions[: skill.metadata.max_prompt_chars].strip()
        if not body:
            continue
        header = f"[ACTIVE SKILL: {skill.metadata.display_name} ({skill.name}) v{skill.metadata.version}]"
        if skill.metadata.requires_confirm:
            header += "\n[CONFIRMATION REQUIRED: Ask the Pilot to confirm before executing mutating tool calls.]"
        blocks.append(f"{header}\n{body}")
    return "\n\n".join(blocks)


def compute_scoped_tools(
    active_skills: list[SkillPackage],
    available_tool_names: Optional[Iterable[str]] = None,
    *,
    include_capture_screen: bool = False,
) -> Optional[list[str]]:
    """Return scoped tool allowlist when skill(s) are active, or None for full default toolset."""
    if not active_skills:
        return None
    allowed: set[str] = set(ALWAYS_SAFE_CORE_TOOLS)
    if include_capture_screen:
        allowed.add("capture_active_screen")
    for s in active_skills:
        allowed.update(s.metadata.allowed_tools)
    if available_tool_names is None:
        return sorted(allowed)
    avail = list(available_tool_names)
    return [t for t in avail if t in allowed]


def filter_declarations_for_skills(
    declarations: list[dict[str, Any]],
    scoped_tools: Optional[list[str]],
) -> list[dict[str, Any]]:
    """Filter Gemini/OpenAI tool declaration dicts down to the active skill scope."""
    if scoped_tools is None:
        return declarations
    allowed = set(scoped_tools)
    out: list[dict[str, Any]] = []
    for d in declarations:
        name = d.get("name") if isinstance(d, dict) else getattr(d, "name", "")
        if name in allowed:
            out.append(d)
    return out


def check_skill_confirmation_gate(
    active_skills: Iterable[SkillPackage],
    *,
    confirmed: bool = False,
    mutating: bool = True,
) -> tuple[bool, str]:
    """Enforce `requires_confirm: true` before executing mutating actions."""
    if not mutating or confirmed:
        return True, ""
    gated = [s.name for s in active_skills if s.metadata.requires_confirm]
    if gated:
        return (
            False,
            f"Confirmation required before executing mutating tool call under skill(s): {', '.join(gated)}.",
        )
    return True, ""


def build_skill_runtime_context(
    query: str,
    *,
    registry: Optional[SkillRegistry] = None,
    active_app: str = "",
    active_title: str = "",
    clipboard_text: str = "",
    has_image: bool = False,
    extra_loaded_skills: Optional[Iterable[str]] = None,
    available_tool_names: Optional[Iterable[str]] = None,
    persona_router: Any = None,
    debug: bool = False,
) -> SkillRuntimeContext:
    """Resolve progressive-disclosure skill context for a single assistant turn."""
    reg = registry or get_default_registry()
    usable = reg.list_usable()
    catalog = build_skill_catalog(usable)

    # Pull focused window metadata from persona_router if not explicitly passed
    persona_name = "default"
    suppress_popups = False
    suppress_tts = False
    try:
        pr = persona_router
        if pr is None:
            from core.context.persona_router import get_persona_router

            pr = get_persona_router()
        profile = pr.get_active_persona()
        persona_name = profile.name
        suppress_popups = not profile.allow_popups
        suppress_tts = not profile.allow_tts
    except Exception:
        pass

    matches, stripped_query = route_skills(
        query,
        usable,
        active_app=active_app,
        active_title=active_title,
        clipboard_text=clipboard_text,
        pinned_skill=reg.pinned_skill,
        has_image=has_image,
        max_skills=MAX_STACKED_SKILLS,
    )
    active_skills = [m.skill for m in matches]

    # Merge any mid-turn dynamically loaded skills (still capped cleanly)
    if extra_loaded_skills:
        existing = {s.name for s in active_skills}
        for name in extra_loaded_skills:
            if name in existing:
                continue
            pkg = reg.get(name)
            if pkg and pkg.is_usable:
                active_skills.append(pkg)
                existing.add(pkg.name)

    instructions_block = build_active_instructions(active_skills)
    scoped_tools = compute_scoped_tools(
        active_skills,
        available_tool_names,
        include_capture_screen=bool(has_image),
    )
    requires_confirm = any(s.metadata.requires_confirm for s in active_skills)
    prompt_chars = len(catalog) + len(instructions_block)

    match_summary = ", ".join(f"{m.name}({m.score:.0f})" for m in matches)
    debug_line = (
        f'[SKILLS] query="{(query or "")[:60]}" active=[{match_summary}] '
        f"tools={scoped_tools if scoped_tools is not None else 'ALL'} prompt_chars={prompt_chars}"
    )
    if debug:
        print(debug_line, flush=True)
    else:
        log.debug(debug_line)

    return SkillRuntimeContext(
        query=query,
        stripped_query=stripped_query,
        catalog_text=catalog,
        active_skills=active_skills,
        matches=matches,
        instructions_block=instructions_block,
        allowed_tools=scoped_tools,
        requires_confirm=requires_confirm,
        prompt_chars=prompt_chars,
        persona_name=persona_name,
        suppress_popups=suppress_popups,
        suppress_tts=suppress_tts,
        debug_line=debug_line,
    )


def format_skill_list_payload(registry: Optional[SkillRegistry] = None) -> dict[str, Any]:
    reg = registry or get_default_registry()
    items = [s.compact_summary() for s in reg.list_all(include_invalid=True)]
    return {"count": len(items), "skills": items}


def load_skill_payload(
    skill_name: str,
    *,
    registry: Optional[SkillRegistry] = None,
) -> dict[str, Any]:
    reg = registry or get_default_registry()
    pkg = reg.get((skill_name or "").strip())
    if pkg is None:
        return {"ok": False, "error": f"Skill '{skill_name}' not found."}
    if not pkg.is_usable:
        return {
            "ok": False,
            "error": f"Skill '{skill_name}' is not usable (status={pkg.display_status}): {pkg.error}",
            "skill": pkg.compact_summary(),
        }
    return {
        "ok": True,
        "name": pkg.name,
        "display_name": pkg.metadata.display_name,
        "version": pkg.metadata.version,
        "allowed_tools": list(pkg.metadata.allowed_tools),
        "requires_confirm": pkg.metadata.requires_confirm,
        "instructions": pkg.instructions[: pkg.metadata.max_prompt_chars],
    }


__all__ = [
    "ALWAYS_SAFE_CORE_TOOLS",
    "build_active_instructions",
    "build_skill_catalog",
    "build_skill_runtime_context",
    "check_skill_confirmation_gate",
    "compute_scoped_tools",
    "filter_declarations_for_skills",
    "format_skill_list_payload",
    "load_skill_payload",
]
