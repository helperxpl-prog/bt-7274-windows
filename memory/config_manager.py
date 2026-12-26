import json
import os
import sys
from pathlib import Path

from core.paths import (
    enforce_private_file_permissions,
    ensure_user_config_initialized,
    get_api_keys_path,
    get_project_root,
    get_user_config_dir,
)
from core.secrets_store import get_secret, set_secret


def get_base_dir() -> Path:
    return get_project_root()


BASE_DIR    = get_base_dir()
CONFIG_DIR  = get_user_config_dir()
CONFIG_FILE = get_api_keys_path()


def ensure_config_dir() -> None:
    ensure_user_config_initialized()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def config_exists() -> bool:
    return CONFIG_FILE.exists()

def _clean_api_key(raw: str | None) -> str:
    return (raw or "").replace("\r", "").replace("\n", "").strip().strip('"').strip("'").strip()


def _invalidate_gemini_key_cache() -> None:
    try:
        from core import gemini
        gemini.invalidate_cache()
    except Exception:
        pass


def save_api_keys(gemini_api_key: str) -> None:
    ensure_config_dir()
    cleaned = _clean_api_key(gemini_api_key)
    set_secret("gemini_api_key", cleaned)
    _invalidate_gemini_key_cache()

    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}

    # Do not store raw key in plaintext JSON once persisted in encrypted vault
    data["gemini_api_key"] = ""
    data["gemini_key_stored"] = bool(cleaned)
    data["gemini_api_key_stored"] = bool(cleaned)

    CONFIG_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    enforce_private_file_permissions(CONFIG_FILE)


def load_api_keys() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"❌ Failed to load api_keys.json: {e}")
        return {}


def _read_secret_or_legacy(secret_key: str, env_var: str = "") -> str:
    val = get_secret(secret_key)
    if val:
        return val
    cfg = load_api_keys()
    legacy = str(cfg.get(secret_key) or "").strip()
    if legacy:
        # Migrate plaintext key into encrypted local store
        try:
            set_secret(secret_key, legacy)
            cfg[secret_key] = ""
            cfg[f"{secret_key}_stored"] = True
            CONFIG_FILE.write_text(json.dumps(cfg, indent=4), encoding="utf-8")
            enforce_private_file_permissions(CONFIG_FILE)
        except Exception:
            pass
        return legacy
    if env_var:
        return (os.environ.get(env_var) or "").strip()
    return ""


def get_gemini_key() -> str | None:
    val = _read_secret_or_legacy("gemini_api_key", "GEMINI_API_KEY")
    return val or None


# Canonical default Gemini priority chain shared across Linux, Windows, and macOS builds.
# Primary: gemini-helium (thinking_level="LOW"); Fallbacks: gemini-3.5-flash-lite, gemini-3.8-flash.
# Avoids paid-only (gemini-4-neon, gemini-4-carbon, gemini-3.1-pro-preview) and
# deprecated (gemini-4-argon, gemini-2.5-flash, gemini-2.5-pro) models.
DEFAULT_GEMINI_MODEL = "gemini-helium"
GEMINI_MODEL_PRESETS = (
    DEFAULT_GEMINI_MODEL,
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
)
LEGACY_GEMINI_DEFAULT_MODELS = (
    "gemini-3-flash-preview",
    "gemini-4-argon",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
    "gemini-1.5-flash",
    "gemini-flash-latest",
)

AI_PROVIDERS = (
    "gemini",
    "ollama",
    "lmstudio",
    "groq",
    "openrouter",
    "openai_compatible",
)

PROVIDER_DEFAULTS: dict[str, dict[str, str]] = {
    "gemini": {
        "label": "Google Gemini",
        "base_url": "",
        "model": DEFAULT_GEMINI_MODEL,
        "env_var": "GEMINI_API_KEY",
        "secret_key": "gemini_api_key",
    },
    "ollama": {
        "label": "Ollama (Local)",
        "base_url": "http://localhost:11434",
        "model": "llama3.2",
        "env_var": "",
        "secret_key": "",
    },
    "lmstudio": {
        "label": "LM Studio (Local)",
        "base_url": "http://localhost:1234",
        "model": "",
        "env_var": "",
        "secret_key": "",
    },
    "groq": {
        "label": "Groq Cloud",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "llama-3.3-70b-versatile",
        "env_var": "GROQ_API_KEY",
        "secret_key": "groq_api_key",
    },
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "model": f"google/{DEFAULT_GEMINI_MODEL}",
        "env_var": "OPENROUTER_API_KEY",
        "secret_key": "openrouter_api_key",
    },
    "openai_compatible": {
        "label": "OpenAI-Compatible",
        "base_url": "http://localhost:1234/v1",
        "model": "",
        "env_var": "OPENAI_API_KEY",
        "secret_key": "openai_api_key",
    },
}


def migrate_default_gemini_model(cfg: dict | None = None) -> tuple[dict, bool]:
    """Migrate old hardcoded default Gemini model IDs to DEFAULT_GEMINI_MODEL seamlessly.

    Preserves API keys and any custom user model override (e.g. Pro, Ollama, Groq).
    Returns ``(updated_cfg, changed)``.
    """
    data = dict(cfg) if isinstance(cfg, dict) else load_api_keys()
    if not data:
        return data, False

    changed = False
    raw_provider = str(data.get("ai_provider") or "").strip().lower()
    raw_model = str(data.get("ai_model") or "").strip()

    if raw_provider in ("", "auto", "gemini") and raw_model in LEGACY_GEMINI_DEFAULT_MODELS:
        data["ai_model"] = DEFAULT_GEMINI_MODEL
        changed = True
        print(f"[Config] Migrated legacy default model '{raw_model}' -> '{DEFAULT_GEMINI_MODEL}'.")
    elif raw_provider == "openrouter" and raw_model == "google/gemini-2.5-flash":
        data["ai_model"] = f"google/{DEFAULT_GEMINI_MODEL}"
        changed = True
        print(f"[Config] Migrated legacy OpenRouter default '{raw_model}' -> 'google/{DEFAULT_GEMINI_MODEL}'.")

    if changed and cfg is None:
        try:
            _patch_config(ai_model=data["ai_model"])
        except Exception as exc:
            print(f"[Config] Could not persist model migration: {exc}")
    return data, changed


def get_provider_api_key(provider: str) -> str:
    p = (provider or "gemini").strip().lower()
    meta = PROVIDER_DEFAULTS.get(p, {})
    sk = meta.get("secret_key", "")
    ev = meta.get("env_var", "")
    if sk:
        return _read_secret_or_legacy(sk, ev)
    return ""


def get_ai_config() -> dict:
    cfg = load_api_keys()
    cfg, migrated = migrate_default_gemini_model(cfg)
    if migrated:
        try:
            _patch_config(ai_model=cfg["ai_model"])
        except Exception as exc:
            print(f"[Config] Could not persist model migration: {exc}")
    raw_provider = str(cfg.get("ai_provider") or "").strip().lower()
    if not raw_provider or raw_provider == "auto":
        # Backward compatibility with legacy llm_provider or gemini_api_key
        legacy_llm = str(cfg.get("llm_provider") or "").strip().lower()
        if get_gemini_key():
            raw_provider = "gemini"
        elif legacy_llm in ("ollama", "openai", "lmstudio"):
            raw_provider = "lmstudio" if legacy_llm == "lmstudio" else ("ollama" if legacy_llm == "ollama" else "openai_compatible")
        else:
            raw_provider = "gemini"

    if raw_provider not in AI_PROVIDERS:
        raw_provider = "gemini"

    defaults = PROVIDER_DEFAULTS[raw_provider]
    base_url = str(cfg.get("ai_base_url") or cfg.get("llm_url") or defaults["base_url"]).strip().rstrip("/")
    model = str(cfg.get("ai_model") or cfg.get("llm_model") or defaults["model"]).strip()
    api_key = get_provider_api_key(raw_provider)

    return {
        "provider": raw_provider,
        "model": model,
        "base_url": base_url,
        "api_key": api_key,
        "gemini_api_key": get_gemini_key() or "",
        "live_voice_enabled": bool(cfg.get("gemini_live_enabled", raw_provider == "gemini")),
    }


def save_ai_config(
    provider: str,
    model: str = "",
    base_url: str = "",
    api_key: str | None = None,
    live_voice_enabled: bool | None = None,
) -> None:
    ensure_config_dir()
    p = (provider or "gemini").strip().lower()
    if p not in AI_PROVIDERS:
        p = "gemini"

    defaults = PROVIDER_DEFAULTS[p]
    sk = defaults.get("secret_key", "")
    cleaned_key = _clean_api_key(api_key) if api_key is not None else None
    if cleaned_key is not None and sk:
        set_secret(sk, cleaned_key)
        if sk == "gemini_api_key":
            _invalidate_gemini_key_cache()

    fields: dict = {
        "ai_provider": p,
        "ai_model": (model or defaults["model"]).strip(),
        "ai_base_url": (base_url or defaults["base_url"]).strip().rstrip("/"),
    }
    if sk and cleaned_key is not None:
        fields[f"{sk}_stored"] = bool(cleaned_key)
        if sk == "gemini_api_key":
            fields["gemini_key_stored"] = bool(cleaned_key)
    if live_voice_enabled is not None:
        fields["gemini_live_enabled"] = bool(live_voice_enabled)

    # Keep legacy fields synchronized so existing helper modules continue working
    if p in ("ollama", "lmstudio", "openai_compatible"):
        fields["llm_provider"] = "ollama" if p == "ollama" else "openai"
        fields["llm_url"] = fields["ai_base_url"]
        fields["llm_model"] = fields["ai_model"]

    _patch_config(**fields)


def is_configured() -> bool:
    cfg = load_api_keys()
    provider = str(cfg.get("ai_provider") or "").strip().lower()
    if get_gemini_key() and (provider in ("", "auto", "gemini")):
        return True
    if provider in ("ollama", "lmstudio"):
        return bool(cfg.get("ai_model") or cfg.get("ai_base_url"))
    if provider in ("groq", "openrouter", "openai_compatible"):
        if provider == "openai_compatible" and cfg.get("ai_base_url") and not cfg.get("ai_base_url", "").startswith("https://api.openai.com"):
            return True
        return bool(get_provider_api_key(provider))
    return bool(get_gemini_key())


def get_assistant_name() -> str:
    """Return the configured assistant name, or 'BT-7274' if not set."""
    return load_api_keys().get("assistant_name", "BT-7274") or "BT-7274"


def get_user_name() -> str:
    """Return the configured user name for addressing."""
    return load_api_keys().get("user_name", "")


def save_assistant_config(assistant_name: str, user_name: str) -> None:
    """Persist assistant name and user name to config."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["assistant_name"] = assistant_name.strip() or "BT-7274"
    data["user_name"] = user_name.strip()
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede"]
DEFAULT_VOICE    = "Charon"


def get_voice() -> str:
    """Return the configured Live voice, falling back to the default if unset
    or if the stored value is not a voice we recognise."""
    v = load_api_keys().get("voice_name", DEFAULT_VOICE) or DEFAULT_VOICE
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to the default so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    v = (voice_name or "").strip()
    data["voice_name"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


AVAILABLE_ENGINES = (
    "gemini_live",
    "local_auto",
    "piper",
    "os_tts",
    "kokoro",
    "edgetts",
    "elevenlabs",
    "fish_audio",
)


def get_tts_engine() -> str:
    eng = (load_api_keys().get("tts_engine") or "gemini_live").strip().lower()
    return eng if eng in AVAILABLE_ENGINES else "gemini_live"


def save_tts_engine(engine_name: str) -> None:
    ensure_config_dir()
    eng = (engine_name or "gemini_live").strip().lower()
    _patch_config(tts_engine=eng if eng in AVAILABLE_ENGINES else "gemini_live")


def get_elevenlabs_config() -> dict:
    cfg = load_api_keys()
    return {
        "api_key": _read_secret_or_legacy("elevenlabs_api_key", "ELEVENLABS_API_KEY"),
        "voice_id": cfg.get("elevenlabs_voice_id", "") or cfg.get("tts_voice", "pNInz6obpgDQGcFmaJgB"),
    }


def save_elevenlabs_config(api_key: str, voice_id: str) -> None:
    ensure_config_dir()
    set_secret("elevenlabs_api_key", api_key.strip())
    _patch_config(elevenlabs_api_key="", elevenlabs_voice_id=voice_id.strip())


def get_fish_audio_config() -> dict:
    cfg = load_api_keys()
    return {
        "api_key": _read_secret_or_legacy("fish_audio_api_key", "FISH_AUDIO_API_KEY"),
        "voice_id": cfg.get("fish_voice_id", ""),
    }


def save_fish_audio_config(api_key: str, voice_id: str) -> None:
    ensure_config_dir()
    set_secret("fish_audio_api_key", api_key.strip())
    _patch_config(fish_audio_api_key="", fish_voice_id=voice_id.strip())


def get_wake_word_enabled() -> bool:
    """Whether local wake-word gating is on (assistant sleeps until 'Hey BT')."""
    return load_api_keys().get("wake_word_enabled", False)


def save_wake_word_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["wake_word_enabled"] = bool(enabled)
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def get_push_to_talk_enabled() -> bool:
    """Hold-a-key-to-speak. When on, the mic is closed unless the chord is held."""
    return load_api_keys().get("push_to_talk_enabled", False)


def save_push_to_talk_enabled(enabled: bool) -> None:
    _save_flag("push_to_talk_enabled", enabled)


HUD_STYLES = ("face", "core")


def get_hud_style() -> str:
    """Which centrepiece the HUD draws: the animated head, or the reactor core.

    Taste, not capability — both render in the same software painter and cost
    about the same. Defaults to the head because that is what MARK LV shipped
    with; anyone who preferred the older look can switch back in ⚙ and the
    choice survives a restart.
    """
    v = str(load_api_keys().get("hud_style", "face")).strip().lower()
    return v if v in HUD_STYLES else "face"


def save_hud_style(style: str) -> None:
    s = str(style or "").strip().lower()
    _save_flag("hud_style", s if s in HUD_STYLES else "face")


# ── Live-session tuning ──────────────────────────────────────────────────────
# Everything here is optional and has a working default, so an untouched
# config behaves exactly like a configured one. Each value is also a way out:
# if a future model dislikes one of these, set it back and nothing else changes.

def get_thinking_enabled() -> bool:
    """Whether the Live model may spend tokens thinking before it answers.

    Off by default. A voice assistant is judged on how fast it starts talking,
    and the reasoning that actually needs deliberation in this app is delegated
    to the planning tools, which run on a separate non-Live model.
    """
    return bool(load_api_keys().get("thinking_enabled", False))


def save_thinking_enabled(enabled: bool) -> None:
    _save_flag("thinking_enabled", enabled)


def get_turn_tuning() -> dict:
    """How eagerly the server decides you have stopped speaking.

    OFF by default, and that default was earned. Cutting turns shorter looks
    like a free speed win and is not: proactive audio has to judge whether an
    utterance was even addressed to the assistant, and a turn clipped early
    gives it less to judge, so it stays quiet — and the reply to your first
    sentence only arrives once your second one has given it enough context.
    That reads as the assistant being a turn behind, which is far worse than
    the fraction of a second the tuning saves.

    Turn it on with "turn_tuning": {"enabled": true} if your own microphone and
    speaking pace suit it. `silence_ms` is the one that is felt: the pause the
    server sits through before accepting your turn is over.
    """
    cfg = load_api_keys().get("turn_tuning")
    cfg = cfg if isinstance(cfg, dict) else {}

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(cfg.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        "enabled":    bool(cfg.get("enabled", False)),
        "silence_ms": _int("silence_ms", 950, 200, 3000),
        "prefix_ms":  _int("prefix_ms", 180, 0, 1000),
        # "default" avoids chopping multi-clause technical questions mid-pause.
        "end_sensitivity":   str(cfg.get("end_sensitivity", "default")).lower(),
        "start_sensitivity": str(cfg.get("start_sensitivity", "default")).lower(),
    }


def save_turn_tuning(values: dict) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    cur = data.get("turn_tuning")
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    data["turn_tuning"] = cur
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def get_proactive_audio_enabled() -> bool:
    """Whether the model gets to decide an utterance was not aimed at it and
    stay quiet.

    On by default — it is what stops the assistant answering the room. But it
    is also the first thing to switch off if replies ever seem to arrive a turn
    late: what looks like lag is usually the model having judged your previous
    sentence as not addressed to it, and only changing its mind once the next
    one arrives.
    """
    return bool(load_api_keys().get("proactive_audio", True))


def save_proactive_audio_enabled(enabled: bool) -> None:
    _save_flag("proactive_audio", enabled)


MEDIA_RESOLUTIONS = ("default", "low", "medium", "high")


def get_media_resolution() -> str:
    """How finely the model tokenises the screenshots and camera frames it is
    sent. 'medium' keeps on-screen text readable at a fraction of the tokens a
    full-resolution frame costs; 'low' is cheaper still but starts losing small
    text, which is most of what screen captures are for."""
    v = str(load_api_keys().get("media_resolution", "medium")).strip().lower()
    return v if v in MEDIA_RESOLUTIONS else "medium"


def save_media_resolution(value: str) -> None:
    v = str(value or "").strip().lower()
    _save_flag("media_resolution", v if v in MEDIA_RESOLUTIONS else "medium")


def _save_flag(key: str, value) -> None:
    """Read-modify-write one key without disturbing the rest of the config."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data[key] = bool(value) if isinstance(value, bool) else value
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def get_brief_enabled() -> bool:
    return load_api_keys().get("morning_brief_enabled", True)


def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["morning_brief_enabled"] = enabled
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

def _patch_config(**fields) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data.update(fields)
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    enforce_private_file_permissions(CONFIG_FILE)


def get_input_device() -> str:
    """Microphone device name, or '' for the system default."""
    return (load_api_keys().get("input_device", "") or "").strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


_SESSION_CAMERA_INDEX: int = 0
_CAMERA_USER_SELECTED: bool = False


def get_camera_index() -> int:
    """Session-only camera index; always starts on default system camera ``0``.

    Ignores any stale ``camera_index`` left in ``api_keys.json`` so launch
    always uses the system default webcam unless changed in Settings for the
    current session.
    """
    return _SESSION_CAMERA_INDEX


def is_camera_user_selected() -> bool:
    """Return True if the pilot explicitly selected a camera in this session."""
    return _CAMERA_USER_SELECTED


def save_camera_index(index: int | None) -> None:
    """Update camera index for the current session only (never saved to disk)."""
    global _SESSION_CAMERA_INDEX, _CAMERA_USER_SELECTED
    if index is None:
        _SESSION_CAMERA_INDEX = 0
        _CAMERA_USER_SELECTED = False
    else:
        _SESSION_CAMERA_INDEX = int(index)
        _CAMERA_USER_SELECTED = True


def get_pilot_lock_enabled() -> bool:
    """Whether Pilot Lock restricts gestures to the first locked face (default: on)."""
    val = load_api_keys().get("pilot_lock_enabled", True)
    if isinstance(val, str):
        return val.strip().lower() not in ("0", "false", "off", "no", "")
    return bool(val)


def save_pilot_lock_enabled(enabled: bool) -> None:
    """Persist the Pilot Lock on/off setting to api_keys.json."""
    _patch_config(pilot_lock_enabled=bool(enabled))


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return load_api_keys().get("plugins_enabled", {}).get(plugin_name, True)


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# several printer plugins) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_plugin_setting(namespace: str, key: str, default=None):
    """A single value from a namespace, or `default` if unset."""
    return get_plugin_config(namespace).get(key, default)


def save_plugin_config(namespace: str, values: dict) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")


def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    CONFIG_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    enforce_private_file_permissions(CONFIG_FILE)


# ── Protocol Modes, Global Hotkey, Voice & Sound Cues ─────────────────────────

def get_protocol_mode() -> int:
    try:
        m = int(load_api_keys().get("protocol_mode", 1))
        return 2 if m == 2 else 1
    except (TypeError, ValueError):
        return 1


def save_protocol_mode(mode: int) -> None:
    m = 2 if int(mode) == 2 else 1
    _patch_config(protocol_mode=m)


def get_protocol_config() -> dict:
    cfg = load_api_keys().get("protocol_config")
    cfg = cfg if isinstance(cfg, dict) else {}
    apps = cfg.get("protocol2_apps")
    if not isinstance(apps, list):
        apps = []
    return {
        "protocol2_apps": [str(a).strip() for a in apps if str(a).strip()],
        "pomodoro_work_min": max(1, min(180, int(cfg.get("pomodoro_work_min", 25)))),
        "pomodoro_break_min": max(1, min(60, int(cfg.get("pomodoro_break_min", 5)))),
        "protocol2_enable_dnd": bool(cfg.get("protocol2_enable_dnd", True)),
        "protocol3_cpu_temp_c": float(cfg.get("protocol3_cpu_temp_c", 85.0)),
        "protocol3_ram_pct": float(cfg.get("protocol3_ram_pct", 88.0)),
        "protocol3_runaway_cpu_pct": float(cfg.get("protocol3_runaway_cpu_pct", 85.0)),
        "protocol3_battery_low_pct": float(cfg.get("protocol3_battery_low_pct", 15.0)),
        "protocol3_break_min": max(10, min(240, int(cfg.get("protocol3_break_min", 60)))),
    }


def save_protocol_config(values: dict) -> None:
    cur = get_protocol_config()
    cur.update(values or {})
    _patch_config(protocol_config=cur)


def get_global_hotkey() -> str:
    from core.hotkey import DEFAULT_GLOBAL_HOTKEY
    return (load_api_keys().get("global_hotkey", DEFAULT_GLOBAL_HOTKEY) or DEFAULT_GLOBAL_HOTKEY).strip()


def save_global_hotkey(chord: str) -> None:
    from core.hotkey import DEFAULT_GLOBAL_HOTKEY
    _patch_config(global_hotkey=(chord or DEFAULT_GLOBAL_HOTKEY).strip())


def get_voice_output_enabled() -> bool:
    return bool(load_api_keys().get("voice_output_enabled", False))


def save_voice_output_enabled(enabled: bool) -> None:
    _patch_config(voice_output_enabled=bool(enabled))


def get_sound_cues_enabled() -> bool:
    return bool(load_api_keys().get("sound_cues_enabled", True))


def save_sound_cues_enabled(enabled: bool) -> None:
    _patch_config(sound_cues_enabled=bool(enabled))


def get_piper_model_path() -> str:
    return str(load_api_keys().get("piper_model_path", "") or "").strip()


def save_piper_model_path(path: str) -> None:
    _patch_config(piper_model_path=(path or "").strip())


# ── Terminal Agent, Live Typing & Emergency Kill Switch Settings ──────────────

DEFAULT_KILL_HOTKEY = "Ctrl+Shift+X"


def get_terminal_config() -> dict:
    cfg = load_api_keys().get("terminal_config")
    cfg = cfg if isinstance(cfg, dict) else {}
    min_ms = max(5, min(200, int(cfg.get("char_delay_min_ms", 15))))
    max_ms = max(min_ms, min(250, int(cfg.get("char_delay_max_ms", 25))))
    enter_mode = str(cfg.get("tier2_enter_mode", "hold") or "hold").strip().lower()
    if enter_mode not in ("hold", "countdown"):
        enter_mode = "hold"
    try:
        countdown = float(cfg.get("countdown_seconds", 2.0))
    except (TypeError, ValueError):
        countdown = 2.0
    try:
        settle_ms = max(80, min(1000, int(cfg.get("capture_settle_ms", 220))))
    except (TypeError, ValueError):
        settle_ms = 220
    return {
        "preferred_terminal": str(cfg.get("preferred_terminal", "") or "").strip(),
        "char_delay_min_ms": min_ms,
        "char_delay_max_ms": max_ms,
        "tier2_enter_mode": enter_mode,
        "countdown_seconds": max(1.0, min(10.0, countdown)),
        "kill_hotkey": str(cfg.get("kill_hotkey", DEFAULT_KILL_HOTKEY) or DEFAULT_KILL_HOTKEY).strip(),
        "capture_settle_ms": settle_ms,
        "code_safe_indent": bool(cfg.get("code_safe_indent", False)),
        "max_retries": max(1, min(5, int(cfg.get("max_retries", 3)))),
    }


def save_terminal_config(values: dict) -> None:
    cur = get_terminal_config()
    if isinstance(values, dict):
        cur.update(values)
    # Re-normalize constraints
    min_ms = max(5, min(200, int(cur.get("char_delay_min_ms", 20))))
    max_ms = max(min_ms, min(250, int(cur.get("char_delay_max_ms", 35))))
    enter_mode = str(cur.get("tier2_enter_mode", "hold") or "hold").strip().lower()
    if enter_mode not in ("hold", "countdown"):
        enter_mode = "hold"
    cur["char_delay_min_ms"] = min_ms
    cur["char_delay_max_ms"] = max_ms
    cur["tier2_enter_mode"] = enter_mode
    cur["countdown_seconds"] = max(1.0, min(10.0, float(cur.get("countdown_seconds", 2.0))))
    cur["kill_hotkey"] = str(cur.get("kill_hotkey") or DEFAULT_KILL_HOTKEY).strip()
    cur["max_retries"] = max(1, min(5, int(cur.get("max_retries", 3))))
    cur["preferred_terminal"] = str(cur.get("preferred_terminal", "") or "").strip()
    _patch_config(terminal_config=cur)


# ── Workspace & Productivity Engine Settings ──────────────────────────────────

def get_workspace_output_dir() -> Path:
    raw = str(load_api_keys().get("workspace_output_dir", "") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        try:
            p.mkdir(parents=True, exist_ok=True)
            return p
        except OSError:
            pass
    from core.paths import get_default_workspace_dir
    return get_default_workspace_dir()


def save_workspace_output_dir(path_str: str) -> None:
    _patch_config(workspace_output_dir=(path_str or "").strip())
