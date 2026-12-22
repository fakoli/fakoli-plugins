"""Multi-provider TTS facade for fakoli-speak.

This module is a thin delegation layer over the provider registry and
playback subsystem.  It re-exports the legacy exception and constant names
so that callers that import them from here continue to work unchanged.
"""

import inspect

from . import cost, playback, registry

# ---------------------------------------------------------------------------
# Re-exports for backward compatibility
# ---------------------------------------------------------------------------

# Exceptions — originally defined here; now live in protocol.py
from .protocol import APIError, APIKeyMissing, NoPlayerFound, TTSError

# Constants — originally defined here; now live in playback.py
PID_FILE = playback.PID_FILE
MAX_CHARS: int = 4000

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def stop() -> None:
    """Stop any running TTS playback."""
    playback.stop()


def status(*, provider_name: str | None = None) -> dict:
    """Return current TTS status including active provider details."""
    playing, pid = playback.is_playing()
    provider = registry.get_provider(provider_name)
    return {
        "playing": playing,
        "pid": pid,
        "provider": provider.name,
        "provider_display": provider.display_name,
        "voice_id": provider.get_voice_id(),
        "model_id": provider.get_model_id(),
    }


def list_voices(*, provider_name: str | None = None) -> list[dict]:
    """List available voices for the active (or specified) provider."""
    provider = registry.get_provider(provider_name)
    voices = provider.list_voices()
    return [
        {
            "voice_id": v.voice_id,
            "name": v.name,
            "language": v.language,
            "gender": v.gender,
            "description": v.description,
        }
        for v in voices
    ]


def _synthesize_with_voice(provider, text: str, voice_id: str | None):
    if voice_id is None:
        return provider.synthesize(text)
    sig = inspect.signature(provider.synthesize)
    if "voice_id" in sig.parameters:
        return provider.synthesize(text, voice_id=voice_id)
    raise TTSError(
        f"Provider {provider.name!r} does not support per-call --voice overrides; "
        f"configure its voice environment variable instead."
    )


def speak(
    text: str,
    *,
    voice_id: str | None = None,
    provider_name: str | None = None,
) -> dict:
    """Synthesize *text* and begin playback. Returns usage metadata.

    Args:
        text: Plain-text string to synthesize.
        voice_id: Optional per-call voice ID or selection mode
                  (e.g. ``"voice_a"``, ``"cycle"``, or ``"random"``).
        provider_name: Optional provider override for this call.

    Raises:
        TTSError: On empty text or unsupported per-call voice override.
        NoPlayerFound: If no supported audio player is available.
        APIKeyMissing: If the active provider is not configured.
        APIError: If the upstream API returns an error.
    """
    if not text.strip():
        raise TTSError("Empty text")

    playback.find_player()  # pre-check before making the API call

    provider = registry.get_provider(provider_name)
    requested_characters = len(text)
    limit = min(provider.max_chars, MAX_CHARS)
    text = text[:limit]
    provider.validate_config()
    playback.stop()

    result = _synthesize_with_voice(provider, text, voice_id)
    playback.play_audio(result.audio_data, result.audio_format)

    entry = cost.record_usage(
        chars=result.char_count,
        voice_id=result.voice_id,
        model_id=result.model_id,
        provider=provider.name,
    )

    return {
        "characters": result.char_count,
        "requested_characters": requested_characters,
        "truncated": requested_characters > limit,
        "cost_usd": entry["cost_usd"],
        "voice_id": result.voice_id,
        "model_id": result.model_id,
        "provider": provider.name,
    }
