"""
core/audio — Smart TTS audio ducking & active call/mic detection for BT-7274.
"""
from core.audio.ducking_guard import (
    CALL_APPS,
    DEFAULT_DUCK_PCT,
    AudioDuckingGuard,
    is_call_or_mic_active,
)

__all__ = [
    "CALL_APPS",
    "DEFAULT_DUCK_PCT",
    "AudioDuckingGuard",
    "is_call_or_mic_active",
]
