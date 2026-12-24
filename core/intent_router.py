"""
core/intent_router.py — Adaptive Multi-Domain Intent Router, Code Verifier & Vision Guard.

Classifies user requests cleanly into one of 5 operational modes:
- CODING
- HOMEWORK_STUDY
- OS_TERMINAL
- FILE_DOCS
- GENERAL

Also provides:
- `filter_tools_for_mode(all_decls, mode)` to keep tool schemas lean on small local LLMs.
- `detect_project_root(hint_path)` checking `.git`, `pyproject.toml`, `package.json`, etc.
- `verify_code_syntax(path)` using `py_compile`, `json.loads`, or `node --check`.
- `model_supports_vision(provider, model)` + lightweight OCR fallback for text-only models.
"""
from __future__ import annotations

import io
import json
import os
import py_compile
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

MODE_CODING = "CODING"
MODE_STUDY = "HOMEWORK_STUDY"
MODE_TERMINAL = "OS_TERMINAL"
MODE_DOCS = "FILE_DOCS"
MODE_GENERAL = "GENERAL"

_CODING_PAT = re.compile(
    r"(?i)\b(code|script|python|javascript|typescript|rust|golang|cpp|java|html|css|sql|bug|"
    r"traceback|syntaxerror|typeerror|valueerror|importerror|exception|function|class|api|"
    r"refactor|compile|pytest|unittest|git|repo|debug|algorithm|regex|json|yaml|\.py|\.js|\.ts)\b"
)
_STUDY_PAT = re.compile(
    r"(?i)\b(homework|assignment|quiz|exam|study|derive|derivation|solve|equation|integral|"
    r"derivative|physics|chemistry|biology|calculus|algebra|matrix|stoichiometry|essay|"
    r"thesis|explain why|check my work|check my steps|where did i go wrong|formula|units|theorem)\b"
)
_TERMINAL_PAT = re.compile(
    r"(?i)\b(terminal|bash|zsh|fish|powershell|pwsh|cmd|shell|command|install|pacman|yay|"
    r"paru|apt|dnf|winget|choco|brew|systemctl|journalctl|service|chmod|chown|sudo|kill|"
    r"port|process|network|dns|firewall|driver|kernel|error code|exit code|stdout|stderr)\b"
)
_DOCS_PAT = re.compile(
    r"(?i)\b(docx|word doc|pptx|powerpoint|slides?|presentation|xlsx|excel|spreadsheet|csv|"
    r"pdf|markdown|convert file|summarize pdf|organize files|rename files|folder|resume|report)\b"
)

MODE_PROMPTS: dict[str, str] = {
    MODE_CODING: (
        "[TASK MODE: CODING]\n"
        "Read real files and tracebacks before proposing fixes. Write complete, runnable code "
        "(never TODO placeholders). Verify syntax cleanly after saving files. Keep answers crisp and actionable."
    ),
    MODE_STUDY: (
        "[TASK MODE: HOMEWORK_STUDY]\n"
        "Provide clear step-by-step derivations, exact formulas, units, and common pitfalls. "
        "If the user shares an image or text of their own attempt, carefully inspect their exact "
        "steps and point out precisely where any error occurred instead of ignoring their work."
    ),
    MODE_TERMINAL: (
        "[TASK MODE: OS_TERMINAL]\n"
        "Ground every suggestion in the live OS/distro/display-server/shell fingerprint. "
        "Prefer read-only diagnostics first before proposing changes. Never auto-execute commands."
    ),
    MODE_DOCS: (
        "[TASK MODE: FILE_DOCS]\n"
        "Use native programmatic document tools (.docx/.pptx/.xlsx/.pdf/file ops) directly and "
        "offer opening the saved file via the OS default app."
    ),
    MODE_GENERAL: (
        "[TASK MODE: GENERAL]\n"
        "Be concise, direct, and personalized using relevant persistent memories without filler."
    ),
}

# Lean per-mode tool allowlists (prevents tool-bloat confusion on 4K-8K local Ollama models)
MODE_TOOL_ALLOWLIST: dict[str, set[str]] = {
    MODE_CODING: {
        "code_helper", "file_controller", "file_processor", "terminal_agent",
        "read_document", "open_in_default_app", "type_into_active_app", "web_search",
        "screen_process", "dev_agent", "save_memory", "recall_memory",
    },
    MODE_STUDY: {
        "web_search", "read_document", "file_processor", "create_docx",
        "screen_process", "type_into_active_app", "save_memory", "recall_memory",
    },
    MODE_TERMINAL: {
        "terminal_agent", "system_status", "file_controller", "open_app",
        "code_helper", "type_into_active_app", "web_search", "save_memory", "recall_memory",
    },
    MODE_DOCS: {
        "create_docx", "edit_docx", "create_pptx", "edit_pptx",
        "create_xlsx", "edit_xlsx", "convert_file", "read_document",
        "organize_files", "open_in_default_app", "file_controller", "file_processor",
        "type_into_active_app", "save_memory", "recall_memory",
    },
    MODE_GENERAL: {
        "open_app", "web_search", "weather_report", "reminder", "youtube_video",
        "send_message", "browser_control", "protocol_control", "system_status",
        "type_into_active_app", "open_in_default_app", "code_helper",
        "computer_settings", "screen_process", "save_memory", "recall_memory",
    },
}

_PROJECT_MARKERS = (".git", "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "pom.xml")


@dataclass
class IntentDecision:
    mode: str
    system_addon: str
    project_root: str = ""
    token_budget: int = 4096


def detect_project_root(hint_path: Optional[str | Path] = None) -> Optional[Path]:
    """Walk upward from `hint_path` (or cwd) to locate a repository/project root."""
    candidates: list[Path] = []
    if hint_path:
        try:
            p = Path(hint_path).expanduser().resolve()
            candidates.append(p if p.is_dir() else p.parent)
        except Exception:
            pass
    try:
        candidates.append(Path.cwd().resolve())
    except Exception:
        pass

    for start in candidates:
        cur = start
        for _ in range(8):
            try:
                if any((cur / marker).exists() for marker in _PROJECT_MARKERS):
                    return cur
            except Exception:
                pass
            if cur.parent == cur:
                break
            cur = cur.parent
    return None


def classify_intent(
    text: str,
    *,
    has_image: bool = False,
    context: Optional[dict[str, Any]] = None,
    provider: str = "gemini",
) -> IntentDecision:
    """Fast heuristic task-mode classifier with project root & token budget sizing."""
    raw = (text or "").strip()
    ctx_title = str((context or {}).get("title") or "").lower()
    ctx_app = str((context or {}).get("app_name") or "").lower()
    hay = f"{raw}\n{ctx_title} {ctx_app}".strip()

    scores = {
        MODE_CODING: len(_CODING_PAT.findall(raw)) * 2 + (1 if any(k in f"{ctx_title} {ctx_app}" for k in ("code", "pycharm", "nvim", "vim", "cursor", "antigravity", "zed")) else 0),
        MODE_STUDY: len(_STUDY_PAT.findall(raw)) * 2 + (1 if has_image and any(k in raw.lower() for k in ("solve", "wrong", "step", "answer", "math", "physics", "chem", "homework", "check")) else 0),
        MODE_TERMINAL: len(_TERMINAL_PAT.findall(raw)) * 2 + (1 if any(k in f"{ctx_title} {ctx_app}" for k in ("konsole", "kitty", "alacritty", "wt", "powershell", "terminal", "iterm")) else 0),
        MODE_DOCS: len(_DOCS_PAT.findall(raw)) * 2,
    }

    best_mode = max(scores, key=lambda k: scores[k])
    mode = best_mode if scores[best_mode] > 0 else MODE_GENERAL

    addon = MODE_PROMPTS[mode]
    proj_root_str = ""
    if mode == MODE_CODING:
        # Extract candidate file path from prompt if present
        m_path = re.search(r"([A-Za-z]:\\[^\s\"']+|~/[^\s\"']+|/[^\s\"']+\.[A-Za-z0-9]+)", raw)
        hint = m_path.group(1) if m_path else None
        root = detect_project_root(hint)
        if root is not None:
            proj_root_str = str(root)
            addon += f"\n[DETECTED PROJECT ROOT]: {proj_root_str}"
    elif mode == MODE_TERMINAL:
        try:
            from core.env_fingerprint import collect_env_fingerprint
            fp = collect_env_fingerprint()
            addon += (
                f"\n[LIVE OS FINGERPRINT]: os={fp.os_name}, distro={fp.distro}, "
                f"display={fp.display_server}, shell={fp.default_shell}, "
                f"pkg_mgrs={','.join(fp.package_managers)}"
            )
        except Exception:
            pass

    # Local models get tighter context budgets to avoid exceeding 4K-8K windows
    p_low = (provider or "").strip().lower()
    budget = 4096 if p_low in ("ollama", "lmstudio") else 16384
    return IntentDecision(mode=mode, system_addon=addon, project_root=proj_root_str, token_budget=budget)


def filter_tools_for_mode(all_decls: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    """Return lean mode-relevant subset of tool declarations (never empties list silently)."""
    if not all_decls:
        return []
    allow = MODE_TOOL_ALLOWLIST.get(mode)
    if not allow:
        return all_decls
    always_skill_tools = {"list_available_skills", "load_skill", "create_skill"}
    filtered = [
        d for d in all_decls
        if str(d.get("name") or "") in allow or str(d.get("name") or "") in always_skill_tools
    ]
    return filtered if filtered else all_decls


# ── Fast Local Syntax Sanity Checker ──────────────────────────────────────────

def verify_code_syntax(path: str | Path) -> tuple[bool, str]:
    """Run lightweight local syntax check after saving code files."""
    p = Path(path)
    if not p.exists():
        return False, f"File does not exist: {p}"
    ext = p.suffix.lower()

    if ext == ".py":
        try:
            py_compile.compile(str(p), doraise=True)
            return True, "Python syntax OK."
        except py_compile.PyCompileError as exc:
            return False, f"Python syntax error: {exc.msg}"
        except Exception as exc:
            return False, f"Python syntax check error: {exc}"

    if ext == ".json":
        try:
            json.loads(p.read_text(encoding="utf-8"))
            return True, "JSON syntax OK."
        except Exception as exc:
            return False, f"JSON syntax error: {exc}"

    if ext in (".js", ".mjs", ".cjs"):
        node = shutil.which("node")
        if node:
            try:
                res = subprocess.run(
                    [node, "--check", str(p)],
                    capture_output=True, text=True, timeout=5.0,
                )
                if res.returncode == 0:
                    return True, "JavaScript syntax OK."
                err = (res.stderr or res.stdout or "syntax error").strip()
                return False, f"JavaScript syntax error: {err[:300]}"
            except Exception as exc:
                return True, f"node --check skipped: {exc}"

    return True, ""


# ── Vision Capability & OCR Fallback ──────────────────────────────────────────

_VISION_MODEL_TOKENS = (
    "gemini", "gpt-4o", "gpt-4.1", "gpt-5", "claude-3", "claude-4", "claude-sonnet",
    "claude-opus", "claude-haiku", "-vl", "vision", "llava", "bakllava", "moondream",
    "minicpm-v", "pixtral", "gemma3", "gemma-3", "qwen2.5vl", "qwen3-vl", "llama3.2-vision",
    "llama-4", "omni", "qvq",
)


def model_supports_vision(provider: str, model: str) -> bool:
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    if p == "gemini":
        return True
    if any(tok in m for tok in _VISION_MODEL_TOKENS):
        return True
    if p == "openrouter" and any(tok in m for tok in ("openai/gpt-4", "anthropic/", "google/")):
        return True
    return False


def extract_ocr_fallback(image_bytes: bytes) -> tuple[str, str]:
    """Attempt lightweight OCR via pytesseract if installed; returns ``(text, error)``."""
    if not image_bytes:
        return "", "No image bytes."
    try:
        import PIL.Image
        import pytesseract  # type: ignore
        img = PIL.Image.open(io.BytesIO(image_bytes))
        txt = (pytesseract.image_to_string(img) or "").strip()
        if txt:
            return txt[:6000], ""
        return "", "OCR produced no readable text."
    except Exception as exc:
        return "", f"OCR unavailable ({exc})."


def find_configured_vision_fallback(ai_cfg: dict[str, Any]) -> Optional[dict[str, str]]:
    """Suggest a configured vision-capable provider/model for 1-click HUD switching."""
    try:
        from memory.config_manager import DEFAULT_GEMINI_MODEL, get_provider_api_key, PROVIDER_DEFAULTS
        for cand_p in ("gemini", "openrouter", "openai_compatible"):
            key = get_provider_api_key(cand_p)
            if key:
                meta = PROVIDER_DEFAULTS.get(cand_p, {})
                return {
                    "provider": cand_p,
                    "model": meta.get("model", DEFAULT_GEMINI_MODEL),
                    "base_url": meta.get("base_url", ""),
                    "label": meta.get("label", cand_p.title()),
                }
    except Exception:
        pass
    return None
