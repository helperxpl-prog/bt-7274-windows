"""
core/skills/__init__.py — BT-7274 Modular Skills System public API.
"""
from core.skills.creator import create_skill, scaffold_skill_template, update_skill, validate_skill_path
from core.skills.loader import (
    get_builtin_skills_dir,
    get_skills_settings_path,
    get_user_skills_dir,
    load_skill_file,
    parse_frontmatter,
)
from core.skills.models import (
    SkillMatch,
    SkillMetadata,
    SkillPackage,
    SkillRuntimeContext,
    SkillStatus,
)
from core.skills.registry import SkillRegistry, get_default_registry
from core.skills.router import extract_explicit_skills, route_skills
from core.skills.runtime import (
    build_active_instructions,
    build_skill_catalog,
    build_skill_runtime_context,
    check_skill_confirmation_gate,
    compute_scoped_tools,
    filter_declarations_for_skills,
    format_skill_list_payload,
    load_skill_payload,
)

__all__ = [
    "SkillMatch",
    "SkillMetadata",
    "SkillPackage",
    "SkillRegistry",
    "SkillRuntimeContext",
    "SkillStatus",
    "build_active_instructions",
    "build_skill_catalog",
    "build_skill_runtime_context",
    "check_skill_confirmation_gate",
    "compute_scoped_tools",
    "create_skill",
    "extract_explicit_skills",
    "filter_declarations_for_skills",
    "format_skill_list_payload",
    "get_builtin_skills_dir",
    "get_default_registry",
    "get_skills_settings_path",
    "get_user_skills_dir",
    "load_skill_file",
    "load_skill_payload",
    "parse_frontmatter",
    "route_skills",
    "scaffold_skill_template",
    "update_skill",
    "validate_skill_path",
]
