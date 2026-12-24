"""
core/skills/models.py — Data models for the BT-7274 Modular Skills System.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional


class SkillStatus(str, Enum):
    READY = "READY"
    OS_NA = "OS N/A"
    MISSING_BIN = "MISSING BIN"
    INVALID = "INVALID"
    DISABLED = "DISABLED"


@dataclass
class SkillMetadata:
    name: str
    display_name: str
    version: str = "1.0.0"
    description: str = ""
    platforms: tuple[str, ...] = ("win32", "linux")
    requires_binaries: tuple[str, ...] = ()
    app_classes: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    priority: int = 50
    requires_confirm: bool = False
    max_prompt_chars: int = 3000
    enabled_by_default: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "version": self.version,
            "description": self.description,
            "platforms": list(self.platforms),
            "requires_binaries": list(self.requires_binaries),
            "app_classes": list(self.app_classes),
            "triggers": list(self.triggers),
            "allowed_tools": list(self.allowed_tools),
            "priority": self.priority,
            "requires_confirm": self.requires_confirm,
            "max_prompt_chars": self.max_prompt_chars,
            "enabled_by_default": self.enabled_by_default,
        }


@dataclass
class SkillPackage:
    metadata: SkillMetadata
    instructions: str
    skill_dir: Path
    skill_md_path: Path
    source: str = "builtin"  # "builtin" | "user" | "user_override"
    status: SkillStatus = SkillStatus.READY
    enabled: bool = True
    error: str = ""
    warnings: list[str] = field(default_factory=list)
    missing_binaries: list[str] = field(default_factory=list)
    has_scripts: bool = False
    scripts_blocked: bool = False

    @property
    def name(self) -> str:
        return self.metadata.name

    @property
    def is_usable(self) -> bool:
        return self.enabled and self.status == SkillStatus.READY

    @property
    def display_status(self) -> str:
        if not self.enabled and self.status == SkillStatus.READY:
            return SkillStatus.DISABLED.value
        return self.status.value

    def catalog_line(self) -> str:
        desc = " ".join(self.metadata.description.split())
        if len(desc) > 140:
            desc = desc[:137] + "..."
        return f"- {self.metadata.name}: {desc}"

    def compact_summary(self) -> dict[str, Any]:
        return {
            "name": self.metadata.name,
            "display_name": self.metadata.display_name,
            "description": self.metadata.description,
            "source": self.source,
            "status": self.display_status,
            "enabled": self.enabled,
            "requires_confirm": self.metadata.requires_confirm,
            "platforms": list(self.metadata.platforms),
            "missing_binaries": list(self.missing_binaries),
            "error": self.error,
        }


@dataclass
class SkillMatch:
    skill: SkillPackage
    score: float
    reasons: list[str] = field(default_factory=list)
    explicit: bool = False
    pinned: bool = False

    @property
    def name(self) -> str:
        return self.skill.name


@dataclass
class SkillRuntimeContext:
    query: str
    stripped_query: str
    catalog_text: str
    active_skills: list[SkillPackage]
    matches: list[SkillMatch]
    instructions_block: str
    allowed_tools: Optional[list[str]]  # None means keep full toolset
    requires_confirm: bool
    prompt_chars: int
    persona_name: str = "default"
    suppress_popups: bool = False
    suppress_tts: bool = False
    debug_line: str = ""

    def active_names(self) -> list[str]:
        return [s.name for s in self.active_skills]


__all__ = [
    "SkillMatch",
    "SkillMetadata",
    "SkillPackage",
    "SkillRuntimeContext",
    "SkillStatus",
]
