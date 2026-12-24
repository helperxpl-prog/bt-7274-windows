"""
core/skills/registry.py — Built-in + User Skill Discovery, Override Precedence,
Settings Persistence, and Hot-Reload.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from core.skills.loader import (
    get_builtin_skills_dir,
    get_known_tool_names,
    get_skills_settings_path,
    get_user_skills_dir,
    load_skill_file,
)
from core.skills.models import SkillPackage, SkillStatus

log = logging.getLogger("bt7274.skills.registry")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".bt_skills_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.flush()
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class SkillRegistry:
    """Thread-safe registry managing built-in and external user skills."""

    def __init__(
        self,
        *,
        builtin_dir: Optional[Path] = None,
        user_dir: Optional[Path] = None,
        settings_path: Optional[Path] = None,
        platform_name: Optional[str] = None,
        binary_probe: Optional[Callable[[str], Optional[str]]] = None,
        known_tools: Optional[set[str]] = None,
        auto_load: bool = True,
    ) -> None:
        self.builtin_dir = Path(builtin_dir) if builtin_dir is not None else get_builtin_skills_dir()
        self.user_dir = Path(user_dir) if user_dir is not None else get_user_skills_dir()
        self.settings_path = Path(settings_path) if settings_path is not None else get_skills_settings_path()
        self._platform_name = platform_name
        self._binary_probe = binary_probe
        self._known_tools = known_tools

        self._lock = threading.RLock()
        self._skills: dict[str, SkillPackage] = {}
        self._invalid_skills: list[SkillPackage] = []
        self._settings: dict[str, Any] = {}
        if auto_load:
            self.reload()

    def _load_settings(self) -> dict[str, Any]:
        if not self.settings_path.is_file():
            return {}
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            log.warning("Could not read settings.json for skills: %s", exc)
            return {}

    def _skills_cfg(self) -> dict[str, Any]:
        raw = self._settings.get("skills")
        return raw if isinstance(raw, dict) else {}

    @property
    def allow_custom_skill_scripts(self) -> bool:
        with self._lock:
            return bool(self._skills_cfg().get("allow_custom_skill_scripts", False))

    @property
    def pinned_skill(self) -> Optional[str]:
        with self._lock:
            val = self._skills_cfg().get("pinned_skill")
            return str(val).strip() if val else None

    def set_pinned_skill(self, skill_name: Optional[str]) -> None:
        with self._lock:
            self._settings = self._load_settings()
            scfg = dict(self._skills_cfg())
            scfg["pinned_skill"] = str(skill_name).strip() if skill_name else None
            self._settings["skills"] = scfg
            _atomic_write_json(self.settings_path, self._settings)

    def set_enabled(self, skill_name: str, enabled: bool) -> bool:
        """Persist enable/disable override in settings.json without modifying SKILL.md."""
        with self._lock:
            pkg = self._skills.get(skill_name)
            if pkg is None:
                return False
            self._settings = self._load_settings()
            scfg = dict(self._skills_cfg())
            overrides = dict(scfg.get("enabled_overrides") or {})
            overrides[skill_name] = bool(enabled)
            scfg["enabled_overrides"] = overrides
            self._settings["skills"] = scfg
            _atomic_write_json(self.settings_path, self._settings)
            pkg.enabled = bool(enabled)
            return True

    def set_priority_override(self, skill_name: str, priority: int) -> bool:
        with self._lock:
            pkg = self._skills.get(skill_name)
            if pkg is None:
                return False
            self._settings = self._load_settings()
            scfg = dict(self._skills_cfg())
            prios = dict(scfg.get("priority_overrides") or {})
            prios[skill_name] = int(priority)
            scfg["priority_overrides"] = prios
            self._settings["skills"] = scfg
            _atomic_write_json(self.settings_path, self._settings)
            pkg.metadata.priority = int(priority)
            return True

    def _scan_root(
        self,
        root: Path,
        *,
        source: str,
        allow_scripts: bool,
        known_tools: set[str],
    ) -> list[SkillPackage]:
        if not root.is_dir():
            return []
        found: list[SkillPackage] = []
        root_resolved = root.resolve()
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return []

        for child in entries:
            if not child.is_dir():
                continue
            skill_md = child / "SKILL.md"
            if not skill_md.exists() and not skill_md.is_symlink():
                continue
            # Extra containment check before even opening symlinked dirs
            try:
                if not skill_md.resolve().is_relative_to(root_resolved):
                    pkg = load_skill_file(
                        skill_md,
                        skills_root=root,
                        source=source,
                        known_tools=known_tools,
                        platform_name=self._platform_name,
                        binary_probe=self._binary_probe,
                        allow_custom_scripts=allow_scripts,
                    )
                    found.append(pkg)
                    continue
            except Exception:
                pass

            pkg = load_skill_file(
                skill_md,
                skills_root=root,
                source=source,
                known_tools=known_tools,
                platform_name=self._platform_name,
                binary_probe=self._binary_probe,
                allow_custom_scripts=allow_scripts,
            )
            found.append(pkg)
        return found

    def reload(self) -> int:
        """Rescan built-in and user skill directories with user-override precedence."""
        with self._lock:
            self._settings = self._load_settings()
            scfg = self._skills_cfg()
            allow_scripts = bool(scfg.get("allow_custom_skill_scripts", False))
            enabled_overrides = dict(scfg.get("enabled_overrides") or {})
            priority_overrides = dict(scfg.get("priority_overrides") or {})
            known_tools = self._known_tools if self._known_tools is not None else get_known_tool_names()

            skills: dict[str, SkillPackage] = {}
            invalids: list[SkillPackage] = []

            for pkg in self._scan_root(
                self.builtin_dir,
                source="builtin",
                allow_scripts=True,
                known_tools=known_tools,
            ):
                if pkg.status == SkillStatus.INVALID:
                    invalids.append(pkg)
                else:
                    skills[pkg.name] = pkg

            for pkg in self._scan_root(
                self.user_dir,
                source="user",
                allow_scripts=allow_scripts,
                known_tools=known_tools,
            ):
                if pkg.status == SkillStatus.INVALID:
                    invalids.append(pkg)
                else:
                    if pkg.name in skills:
                        pkg.source = "user_override"
                    skills[pkg.name] = pkg

            for name, pkg in skills.items():
                if name in enabled_overrides:
                    pkg.enabled = bool(enabled_overrides[name])
                if name in priority_overrides:
                    try:
                        pkg.metadata.priority = int(priority_overrides[name])
                    except (TypeError, ValueError):
                        pass

            self._skills = skills
            self._invalid_skills = invalids
            return len(skills)

    def get(self, name: str) -> Optional[SkillPackage]:
        with self._lock:
            return self._skills.get((name or "").strip())

    def list_all(self, *, include_invalid: bool = True) -> list[SkillPackage]:
        with self._lock:
            out = sorted(
                self._skills.values(),
                key=lambda s: (-s.metadata.priority, s.metadata.name),
            )
            if include_invalid:
                out.extend(self._invalid_skills)
            return out

    def list_usable(self) -> list[SkillPackage]:
        with self._lock:
            return sorted(
                (s for s in self._skills.values() if s.is_usable),
                key=lambda s: (-s.metadata.priority, s.metadata.name),
            )


_REG_LOCK = threading.Lock()
_DEFAULT_REGISTRY: Optional[SkillRegistry] = None


def get_default_registry() -> SkillRegistry:
    global _DEFAULT_REGISTRY
    with _REG_LOCK:
        if _DEFAULT_REGISTRY is None:
            _DEFAULT_REGISTRY = SkillRegistry()
        return _DEFAULT_REGISTRY


__all__ = ["SkillRegistry", "get_default_registry"]
