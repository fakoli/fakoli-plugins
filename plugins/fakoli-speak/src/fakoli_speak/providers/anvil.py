"""Anvil Voice local TTS provider.

Supports both:
- Direct Anvil Voice TTS serves (e.g. MLX-Audio / Kokoro-FastAPI on loopback):
    GET  {base_url}/audio/voices
    POST {base_url}/audio/speech  -> raw audio bytes + X-Anvil-Voice-Id header
- Anvil Serving Capability Gateway router (/v1/audio/speech):
    GET  {base_url}/audio/voices[?route=...]
    POST {base_url}/audio/speech  -> JSON {"audio_b64", "sample_rate", "voice"}

Environment variables:
    ANVIL_VOICE_TTS_URL   — optional, default: http://127.0.0.1:30111/v1
    ANVIL_VOICE_TTS_MODEL — optional; auto-discovered when unset in direct mode
    ANVIL_VOICE_TTS_VOICE — optional, default: cycle (<voice_id> | cycle | random | default)
    ANVIL_VOICE_TTS_MODE  — optional: auto (default) | direct | gateway
    ANVIL_VOICE_TTS_ROUTE — optional Capability Gateway TTS route name
    ANVIL_VOICE_API_KEY   — optional bearer token (falls back to ANVIL_ROUTER_TOKEN)
"""

from __future__ import annotations

import base64
import os
import struct
from typing import Any

import httpx

from .. import registry
from ..protocol import APIError, CostRate, SpeakResult, Voice

_DEFAULT_BASE_URL = "http://127.0.0.1:30111/v1"
_DEFAULT_VOICE = "cycle"
_DEFAULT_MODE = "auto"
_VALID_MODES = frozenset({"auto", "direct", "gateway"})
_DEFAULT_SAMPLE_RATE = 24_000


def _wrap_pcm16_wav(pcm_data: bytes, sample_rate: int = _DEFAULT_SAMPLE_RATE) -> bytes:
    """Prepend a 44-byte RIFF/WAV header for 16-bit mono signed PCM."""
    channels = 1
    bits_per_sample = 16
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    data_size = len(pcm_data)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + pcm_data


def _format_api_error(resp: httpx.Response) -> str:
    """Build a concise error message from an Anvil Voice HTTP error response."""
    try:
        payload = resp.json()
    except ValueError:
        payload = None

    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, dict):
            msg = str(detail.get("error") or detail.get("message") or detail)
            avail = detail.get("available_voices")
            if isinstance(avail, list) and avail:
                msg = f"{msg} (available: {', '.join(str(v) for v in avail)})"
            return f"Anvil Voice returned HTTP {resp.status_code}: {msg}"
        if isinstance(detail, str) and detail:
            return f"Anvil Voice returned HTTP {resp.status_code}: {detail}"
        error = payload.get("error")
        if isinstance(error, dict):
            msg = str(error.get("message") or error)
            return f"Anvil Voice returned HTTP {resp.status_code}: {msg}"
        if isinstance(error, str) and error:
            return f"Anvil Voice returned HTTP {resp.status_code}: {error}"

    return f"Anvil Voice returned HTTP {resp.status_code}: {resp.text[:500]}"


class AnvilVoiceProvider:
    """TTS provider backed by a local Anvil Voice serve or Capability Gateway."""

    @property
    def name(self) -> str:
        return "anvil"

    @property
    def display_name(self) -> str:
        return "Anvil Voice (Local)"

    @property
    def max_chars(self) -> int:
        return 4000

    # ------------------------------------------------------------------
    # Configuration helpers
    # ------------------------------------------------------------------

    def _base_url(self) -> str:
        raw = os.environ.get("ANVIL_VOICE_TTS_URL", _DEFAULT_BASE_URL).strip()
        if not raw:
            raw = _DEFAULT_BASE_URL
        return raw.rstrip("/")

    def _mode(self) -> str:
        raw = os.environ.get("ANVIL_VOICE_TTS_MODE", _DEFAULT_MODE).strip().lower()
        return raw or _DEFAULT_MODE

    def _route(self) -> str:
        return os.environ.get("ANVIL_VOICE_TTS_ROUTE", "").strip()

    def _use_gateway_mode(self) -> bool:
        mode = self._mode()
        if mode == "gateway":
            return True
        if mode == "direct":
            return False
        return bool(self._route())

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = (
            os.environ.get("ANVIL_VOICE_API_KEY", "").strip()
            or os.environ.get("ANVIL_ROUTER_TOKEN", "").strip()
        )
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def validate_config(self) -> None:
        base_url = self._base_url()
        try:
            parsed = httpx.URL(base_url)
        except httpx.InvalidURL as exc:
            raise APIError(
                f"ANVIL_VOICE_TTS_URL is not a valid URL ({base_url!r}): {exc}"
            ) from exc
        if parsed.scheme not in ("http", "https") or not parsed.host:
            raise APIError(
                f"ANVIL_VOICE_TTS_URL must be an http:// or https:// URL with a host (got {base_url!r})"
            )
        mode = self._mode()
        if mode not in _VALID_MODES:
            raise APIError(
                f"ANVIL_VOICE_TTS_MODE must be one of {sorted(_VALID_MODES)} (got {mode!r})"
            )

    def get_voice_id(self) -> str:
        return os.environ.get("ANVIL_VOICE_TTS_VOICE", _DEFAULT_VOICE).strip() or _DEFAULT_VOICE

    def get_model_id(self) -> str:
        configured = os.environ.get("ANVIL_VOICE_TTS_MODEL", "").strip()
        return configured or "auto"

    # ------------------------------------------------------------------
    # Pricing
    # ------------------------------------------------------------------

    def get_cost_rates(self) -> list[CostRate]:
        return [CostRate(model_id=self.get_model_id(), cost_per_1k_chars=0.0)]

    def get_default_cost_rate(self) -> CostRate:
        return CostRate(model_id=self.get_model_id(), cost_per_1k_chars=0.0)

    # ------------------------------------------------------------------
    # Voice listing
    # ------------------------------------------------------------------

    def _fetch_voices_payload(self) -> dict[str, Any]:
        self.validate_config()
        url = f"{self._base_url()}/audio/voices"
        params: dict[str, str] = {}
        route = self._route()
        if self._use_gateway_mode() and route:
            params["route"] = route

        try:
            resp = httpx.get(
                url,
                headers={k: v for k, v in self._headers().items() if k != "Content-Type"},
                params=params or None,
                timeout=15,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise APIError(f"Anvil Voice /audio/voices request failed: {exc}") from exc

        if resp.status_code != 200:
            raise APIError(_format_api_error(resp))

        try:
            payload = resp.json()
        except ValueError as exc:
            raise APIError(f"Anvil Voice /audio/voices returned non-JSON: {exc}") from exc

        if not isinstance(payload, dict):
            raise APIError("Anvil Voice /audio/voices returned unexpected JSON shape")
        return payload

    def list_voices(self) -> list[Voice]:
        """Fetch available voices from GET /v1/audio/voices."""
        payload = self._fetch_voices_payload()
        voices: list[Voice] = []

        raw_data = payload.get("data")
        if isinstance(raw_data, list):
            for item in raw_data:
                if isinstance(item, str) and item.strip():
                    vid = item.strip()
                    voices.append(
                        Voice(
                            voice_id=vid,
                            name=vid,
                            language="en",
                            gender="unknown",
                            description="",
                        )
                    )
                elif isinstance(item, dict):
                    vid = str(item.get("id") or item.get("voice_id") or "").strip()
                    if not vid:
                        continue
                    name = str(item.get("name") or vid).strip()
                    language = str(
                        item.get("locale") or item.get("language") or "en"
                    ).strip()
                    gender = str(item.get("gender") or "unknown").strip()
                    desc_parts: list[str] = []
                    if item.get("description"):
                        desc_parts.append(str(item["description"]).strip())
                    if item.get("source_id"):
                        desc_parts.append(f"source_id={item['source_id']}")
                    voices.append(
                        Voice(
                            voice_id=vid,
                            name=name,
                            language=language,
                            gender=gender,
                            description="; ".join(desc_parts),
                        )
                    )
            return voices

        raw_voices = payload.get("voices")
        if isinstance(raw_voices, list):
            for item in raw_voices:
                vid = str(item).strip()
                if not vid:
                    continue
                voices.append(
                    Voice(
                        voice_id=vid,
                        name=vid,
                        language="en",
                        gender="unknown",
                        description="",
                    )
                )
            return voices

        return voices

    def _resolve_direct_model(self) -> str:
        configured = os.environ.get("ANVIL_VOICE_TTS_MODEL", "").strip()
        if configured:
            return configured
        try:
            payload = self._fetch_voices_payload()
            model = str(payload.get("model") or "").strip()
            if model:
                return model
        except APIError:
            pass
        return "default"

    # ------------------------------------------------------------------
    # Synthesis
    # ------------------------------------------------------------------

    def synthesize(self, text: str, *, voice_id: str | None = None) -> SpeakResult:
        """Convert *text* to audio via Anvil Voice /v1/audio/speech.

        Args:
            text: Plain-text string to synthesize.
            voice_id: Optional per-call voice ID or selection mode
                      (``<voice_id>``, ``"cycle"``, or ``"random"``).
        """
        self.validate_config()
        requested_voice = (voice_id or "").strip() or self.get_voice_id()
        text = text[: self.max_chars]
        char_count = len(text)
        url = f"{self._base_url()}/audio/speech"

        use_gateway = self._use_gateway_mode()
        configured_model = os.environ.get("ANVIL_VOICE_TTS_MODEL", "").strip()
        if use_gateway:
            model_id = configured_model or "tts"
            payload: dict[str, Any] = {
                "purpose": "tts",
                "input": text,
                "voice": requested_voice,
                "response_format": "pcm16",
            }
            if configured_model:
                payload["model"] = configured_model
            route = self._route()
            if route:
                payload["route"] = route
        else:
            model_id = self._resolve_direct_model()
            payload = {
                "model": model_id,
                "input": text,
                "voice": requested_voice,
                "response_format": "wav",
            }

        try:
            resp = httpx.post(
                url,
                headers=self._headers(),
                json=payload,
                timeout=120,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise APIError(f"Anvil Voice TTS request failed: {exc}") from exc

        if resp.status_code != 200:
            raise APIError(_format_api_error(resp))

        content_type = resp.headers.get("content-type", "").lower()
        if "application/json" in content_type:
            try:
                body = resp.json()
                b64_audio = body["audio_b64"]
            except (ValueError, KeyError, TypeError) as exc:
                raise APIError(
                    f"Unexpected Anvil Voice gateway JSON response: {exc}"
                ) from exc
            try:
                pcm_data = base64.b64decode(b64_audio, validate=True)
            except Exception as exc:
                raise APIError(
                    f"Failed to decode audio_b64 from Anvil Voice response: {exc}"
                ) from exc
            raw_sr = body.get("sample_rate")
            if raw_sr is None:
                sample_rate = _DEFAULT_SAMPLE_RATE
            elif isinstance(raw_sr, bool):
                raise APIError(
                    f"Invalid sample_rate in Anvil Voice response: {raw_sr!r}"
                )
            else:
                try:
                    sample_rate = int(raw_sr)
                except (ValueError, TypeError) as exc:
                    raise APIError(
                        f"Invalid sample_rate in Anvil Voice response: {raw_sr!r}"
                    ) from exc
            if sample_rate <= 0 or sample_rate > 0x7FFFFFFF:
                raise APIError(
                    f"Out-of-range sample_rate in Anvil Voice response: {sample_rate}"
                )
            try:
                audio_data = _wrap_pcm16_wav(pcm_data, sample_rate=sample_rate)
            except struct.error as exc:
                raise APIError(
                    f"Failed to encode WAV header for Anvil Voice response: {exc}"
                ) from exc
            resolved_voice = str(body.get("voice") or requested_voice)
            resolved_model = str(body.get("model") or model_id)
            return SpeakResult(
                audio_data=audio_data,
                audio_format="wav",
                char_count=char_count,
                voice_id=resolved_voice,
                model_id=resolved_model,
            )

        resolved_voice = (
            resp.headers.get("x-anvil-voice-id", "").strip() or requested_voice
        )
        if "audio/mpeg" in content_type or "audio/mp3" in content_type:
            audio_format = "mp3"
            audio_data = resp.content
        elif "audio/pcm" in content_type:
            audio_format = "wav"
            audio_data = _wrap_pcm16_wav(resp.content, sample_rate=_DEFAULT_SAMPLE_RATE)
        else:
            audio_format = "wav"
            audio_data = resp.content

        return SpeakResult(
            audio_data=audio_data,
            audio_format=audio_format,
            char_count=char_count,
            voice_id=resolved_voice,
            model_id=model_id,
        )


# ---------------------------------------------------------------------------
# Self-registration
# ---------------------------------------------------------------------------

registry.register(AnvilVoiceProvider())
