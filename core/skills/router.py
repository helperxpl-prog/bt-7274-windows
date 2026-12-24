"""
core/skills/router.py — Intelligent Multi-Signal Skill Router.

Deterministic weights:
  1. Explicit `@skill_name` / `/skill_name` invocation: +1000
  2. Pinned skill from HUD/UI: +500
  3. Active window context match (`app_classes`): +35
  4. Exact phrase / word-boundary trigger match: +40 each (capped at +80)
  5. Keyword/token overlap with name/display_name/description: +10 each (capped at +30)
  6. Priority tie-breaker: +priority / 100

Auto-activation threshold: score >= 35
Max stacked skills per turn: 2
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from core.skills.models import SkillMatch, SkillPackage

EXPLICIT_SCORE = 1000.0
PINNED_SCORE = 500.0
APP_CLASS_SCORE = 35.0
TRIGGER_SCORE = 40.0
TRIGGER_CAP = 80.0
TOKEN_SCORE = 10.0
TOKEN_CAP = 30.0
AUTO_ACTIVATE_THRESHOLD = 35.0
MAX_STACKED_SKILLS = 2

_EXPLICIT_RE = re.compile(r"(?:^|(?<=\s))[@/]([a-z0-9_]{2,48})(?=\s|$|[.,!?;:])", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "your", "have", "has",
        "was", "were", "are", "not", "but", "can", "will", "just", "into", "using",
        "use", "used", "about", "what", "when", "where", "which", "who", "how",
        "why", "hey", "hello", "please", "help", "need", "want", "make", "tell",
        "give", "show", "check", "run", "get", "set", "all", "any", "one", "two",
        "our", "you", "its", "their", "then", "than", "also", "more", "some",
        "time", "now", "here", "there", "mode", "tool", "tools", "file", "files",
    }
)


def extract_explicit_skills(query: str, known_names: Iterable[str]) -> tuple[list[str], str]:
    """Extract valid `@skill` / `/skill` tokens and return `(matched_names, stripped_query)`."""
    known = {n.lower(): n for n in known_names}
    found: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        raw = match.group(1).lower()
        if raw in known:
            canon = known[raw]
            if canon not in found:
                found.append(canon)
            return ""
        return match.group(0)

    stripped = _EXPLICIT_RE.sub(_repl, query or "")
    stripped = re.sub(r"\s{2,}", " ", stripped).strip()
    return found, stripped


def _phrase_matches(phrase: str, haystack: str) -> bool:
    p = (phrase or "").strip().lower()
    if not p:
        return False
    # Handle dot-prefixed extensions like ".ino" cleanly
    if p.startswith("."):
        return re.search(rf"(?<![a-z0-9_]){re.escape(p)}(?![a-z0-9_])", haystack) is not None
    return re.search(rf"\b{re.escape(p)}\b", haystack) is not None


def _meaningful_tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS}


def route_skills(
    query: str,
    skills: Iterable[SkillPackage],
    *,
    active_app: str = "",
    active_title: str = "",
    clipboard_text: str = "",
    pinned_skill: Optional[str] = None,
    has_image: bool = False,
    threshold: float = AUTO_ACTIVATE_THRESHOLD,
    max_skills: int = MAX_STACKED_SKILLS,
) -> tuple[list[SkillMatch], str]:
    """Score usable skills and return `(top_matches, stripped_query)`."""
    usable = [s for s in skills if s.is_usable]
    if not usable:
        return [], (query or "").strip()

    explicit_names, stripped_query = extract_explicit_skills(query, (s.name for s in usable))
    explicit_set = set(explicit_names)

    # Search query + optional attached clipboard snippet for triggers
    q_low = (stripped_query or query or "").lower()
    clip_low = (clipboard_text or "")[:2000].lower()
    trigger_hay = f"{q_low}\n{clip_low}".strip()
    app_hay = f"{active_app} {active_title}".lower()
    q_tokens = _meaningful_tokens(q_low)

    matches: list[SkillMatch] = []
    for skill in usable:
        score = 0.0
        reasons: list[str] = []
        is_explicit = skill.name in explicit_set
        is_pinned = bool(pinned_skill and skill.name == pinned_skill)

        if is_explicit:
            score += EXPLICIT_SCORE
            reasons.append("explicit")
        if is_pinned:
            score += PINNED_SCORE
            reasons.append("pinned")

        # Active window context boost
        if app_hay.strip() and skill.metadata.app_classes:
            matched_app = next((ac for ac in skill.metadata.app_classes if ac and ac in app_hay), None)
            if matched_app:
                score += APP_CLASS_SCORE
                reasons.append(f"app:{matched_app}")

        # Phrase trigger matches
        trig_pts = 0.0
        matched_trigs: list[str] = []
        if trigger_hay and skill.metadata.triggers:
            for trig in skill.metadata.triggers:
                if _phrase_matches(trig, trigger_hay):
                    trig_pts += TRIGGER_SCORE
                    matched_trigs.append(trig)
                    if trig_pts >= TRIGGER_CAP:
                        trig_pts = TRIGGER_CAP
                        break
        if trig_pts > 0:
            score += trig_pts
            reasons.append(f"trigger:{','.join(matched_trigs[:3])}")

        # Vision boost for screen_analyst when an image is attached
        if has_image and skill.name == "screen_analyst":
            score += TRIGGER_SCORE
            reasons.append("attached_image")

        # Keyword overlap with name/display_name/description
        if q_tokens:
            meta_tokens = _meaningful_tokens(
                f"{skill.metadata.name.replace('_', ' ')} {skill.metadata.display_name} {skill.metadata.description}"
            )
            overlap = sorted(q_tokens & meta_tokens)
            if overlap:
                ov_pts = min(TOKEN_CAP, len(overlap) * TOKEN_SCORE)
                score += ov_pts
                reasons.append(f"overlap:{','.join(overlap[:3])}")

        # Only add tie-breaker when there is at least some signal
        if score > 0:
            score += float(skill.metadata.priority) / 100.0

        if is_explicit or is_pinned or score >= threshold:
            matches.append(
                SkillMatch(
                    skill=skill,
                    score=round(score, 2),
                    reasons=reasons,
                    explicit=is_explicit,
                    pinned=is_pinned,
                )
            )

    matches.sort(key=lambda m: (-m.score, -m.skill.metadata.priority, m.skill.name))
    return matches[: max(1, int(max_skills))], (stripped_query or (query or "").strip())


__all__ = [
    "APP_CLASS_SCORE",
    "AUTO_ACTIVATE_THRESHOLD",
    "EXPLICIT_SCORE",
    "MAX_STACKED_SKILLS",
    "PINNED_SCORE",
    "TOKEN_CAP",
    "TOKEN_SCORE",
    "TRIGGER_CAP",
    "TRIGGER_SCORE",
    "extract_explicit_skills",
    "route_skills",
]
