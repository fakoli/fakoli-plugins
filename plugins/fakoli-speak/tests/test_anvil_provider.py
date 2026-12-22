"""Hermetic unit tests for the Anvil Voice local TTS provider and CLI overrides."""

from __future__ import annotations

import base64
import json
from unittest.mock import MagicMock, patch

import pytest

from fakoli_speak import cli, playback, registry, tts
from fakoli_speak.protocol import APIError, TTSProvider, TTSError
from fakoli_speak.providers.anvil import AnvilVoiceProvider


def _mock_response(
    *,
    status_code: int = 200,
    content: bytes = b"",
    json_body: object | None = None,
    headers: dict[str, str] | None = None,
    text: str = "",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    resp.headers = {k.lower(): v for k, v in (headers or {}).items()}
    if json_body is not None:
        resp.json.return_value = json_body
        resp.text = json.dumps(json_body)
    else:
        resp.json.side_effect = ValueError("not json")
        resp.text = text
    return resp


class TestAnvilProviderRegistration:
    def test_auto_registered_and_satisfies_protocol(self):
        assert "anvil" in registry.get_provider_names()
        provider = registry.get_provider("anvil")
        assert isinstance(provider, TTSProvider)
        assert isinstance(provider, AnvilVoiceProvider)
        assert provider.get_default_cost_rate().cost_per_1k_chars == 0.0

    def test_validate_config_checks_url_and_mode(self, monkeypatch):
        provider = AnvilVoiceProvider()
        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30111/v1")
        monkeypatch.setenv("ANVIL_VOICE_TTS_MODE", "auto")
        provider.validate_config()

        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "ftp://127.0.0.1:30111/v1")
        with pytest.raises(APIError, match="http:// or https://"):
            provider.validate_config()

        for bad_url in ("http://127.0.0.1:badport/v1", "http://:30111/v1"):
            monkeypatch.setenv("ANVIL_VOICE_TTS_URL", bad_url)
            with pytest.raises(APIError):
                provider.validate_config()

        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30111/v1")
        monkeypatch.setenv("ANVIL_VOICE_TTS_MODE", "bogus")
        with pytest.raises(APIError, match="ANVIL_VOICE_TTS_MODE"):
            provider.validate_config()


class TestAnvilListVoices:
    @patch("fakoli_speak.providers.anvil.httpx.get")
    def test_parses_curated_catalog_shape(self, mock_get, monkeypatch):
        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30111/v1")
        monkeypatch.delenv("ANVIL_VOICE_TTS_ROUTE", raising=False)
        monkeypatch.delenv("ANVIL_VOICE_API_KEY", raising=False)
        monkeypatch.delenv("ANVIL_ROUTER_TOKEN", raising=False)

        mock_get.return_value = _mock_response(
            json_body={
                "object": "list",
                "default_voice": "cycle",
                "modes": ["fixed", "cycle", "random"],
                "data": [
                    {
                        "id": "voice_a",
                        "name": "Voice A",
                        "locale": "en-US",
                        "gender": "female",
                        "source_id": "src_a",
                        "description": "Warm narrator",
                    },
                    {
                        "id": "voice_b",
                        "name": "Voice B",
                        "locale": "en-US",
                        "gender": "male",
                    },
                ],
            },
            headers={"content-type": "application/json"},
        )

        voices = tts.list_voices(provider_name="anvil")
        assert len(voices) == 2
        assert voices[0]["voice_id"] == "voice_a"
        assert voices[0]["language"] == "en-US"
        assert voices[0]["gender"] == "female"
        assert "source_id=src_a" in voices[0]["description"]
        assert voices[1]["voice_id"] == "voice_b"

        mock_get.assert_called_once()
        args, kwargs = mock_get.call_args
        assert args[0] == "http://127.0.0.1:30111/v1/audio/voices"
        assert kwargs["params"] is None

    @patch("fakoli_speak.providers.anvil.httpx.get")
    def test_parses_kokoro_voices_shape_and_sends_route_and_auth(
        self, mock_get, monkeypatch
    ):
        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30000/v1/")
        monkeypatch.setenv("ANVIL_VOICE_TTS_ROUTE", "tts.local")
        monkeypatch.setenv("ANVIL_VOICE_API_KEY", "test-token")

        mock_get.return_value = _mock_response(
            json_body={"voices": ["af_heart", "am_adam"]},
            headers={"content-type": "application/json"},
        )

        voices = tts.list_voices(provider_name="anvil")
        assert [v["voice_id"] for v in voices] == ["af_heart", "am_adam"]
        args, kwargs = mock_get.call_args
        assert args[0] == "http://127.0.0.1:30000/v1/audio/voices"
        assert kwargs["params"] == {"route": "tts.local"}
        assert kwargs["headers"]["Authorization"] == "Bearer test-token"

    @patch("fakoli_speak.providers.anvil.httpx.get")
    def test_direct_mode_omits_route_query_param_even_when_env_set(
        self, mock_get, monkeypatch
    ):
        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30111/v1")
        monkeypatch.setenv("ANVIL_VOICE_TTS_MODE", "direct")
        monkeypatch.setenv("ANVIL_VOICE_TTS_ROUTE", "tts.local")
        mock_get.return_value = _mock_response(
            json_body={"voices": ["af_heart"]},
            headers={"content-type": "application/json"},
        )

        tts.list_voices(provider_name="anvil")
        _, kwargs = mock_get.call_args
        assert kwargs["params"] is None


class TestAnvilSynthesize:
    @patch("fakoli_speak.providers.anvil.httpx.post")
    def test_direct_mode_returns_resolved_voice_from_header(
        self, mock_post, monkeypatch
    ):
        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30111/v1")
        monkeypatch.setenv("ANVIL_VOICE_TTS_MODEL", "demo-tts")
        monkeypatch.setenv("ANVIL_VOICE_TTS_VOICE", "cycle")
        monkeypatch.delenv("ANVIL_VOICE_TTS_ROUTE", raising=False)
        monkeypatch.delenv("ANVIL_VOICE_TTS_MODE", raising=False)

        mock_post.return_value = _mock_response(
            content=b"RIFFdemo",
            headers={
                "content-type": "audio/wav",
                "x-anvil-voice-id": "voice_b",
            },
        )

        provider = AnvilVoiceProvider()
        res = provider.synthesize("Hello Anvil", voice_id="random")
        assert res.audio_data == b"RIFFdemo"
        assert res.audio_format == "wav"
        assert res.voice_id == "voice_b"
        assert res.model_id == "demo-tts"
        assert res.char_count == len("Hello Anvil")

        args, kwargs = mock_post.call_args
        assert args[0] == "http://127.0.0.1:30111/v1/audio/speech"
        assert kwargs["json"] == {
            "model": "demo-tts",
            "input": "Hello Anvil",
            "voice": "random",
            "response_format": "wav",
        }

    @patch("fakoli_speak.providers.anvil.httpx.post")
    def test_gateway_mode_decodes_pcm16_json_to_wav(self, mock_post, monkeypatch):
        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30000/v1")
        monkeypatch.setenv("ANVIL_VOICE_TTS_ROUTE", "tts.local")
        monkeypatch.setenv("ANVIL_ROUTER_TOKEN", "router-secret")
        monkeypatch.delenv("ANVIL_VOICE_API_KEY", raising=False)
        monkeypatch.delenv("ANVIL_VOICE_TTS_MODEL", raising=False)

        pcm = b"\x00\x01\x02\x03" * 8
        mock_post.return_value = _mock_response(
            json_body={
                "audio_b64": base64.b64encode(pcm).decode("ascii"),
                "sample_rate": 24000,
                "voice": "voice_a",
                "model": "phonon-31m",
            },
            headers={"content-type": "application/json"},
        )

        provider = AnvilVoiceProvider()
        res = provider.synthesize("Gateway test", voice_id="cycle")
        assert res.audio_format == "wav"
        assert res.audio_data[:4] == b"RIFF"
        assert res.audio_data[8:12] == b"WAVE"
        assert res.audio_data[44:] == pcm
        assert res.voice_id == "voice_a"
        assert res.model_id == "phonon-31m"

        _, kwargs = mock_post.call_args
        assert kwargs["headers"]["Authorization"] == "Bearer router-secret"
        assert kwargs["json"] == {
            "purpose": "tts",
            "input": "Gateway test",
            "voice": "cycle",
            "response_format": "pcm16",
            "route": "tts.local",
        }

    @patch("fakoli_speak.providers.anvil.httpx.post")
    def test_unknown_voice_400_lists_available_voices(self, mock_post, monkeypatch):
        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30111/v1")
        monkeypatch.setenv("ANVIL_VOICE_TTS_MODEL", "demo-tts")
        monkeypatch.delenv("ANVIL_VOICE_TTS_ROUTE", raising=False)

        mock_post.return_value = _mock_response(
            status_code=400,
            json_body={
                "detail": {
                    "error": "Unknown voice 'nope'",
                    "available_voices": ["voice_a", "voice_b"],
                }
            },
            headers={"content-type": "application/json"},
        )

        provider = AnvilVoiceProvider()
        with pytest.raises(APIError, match="available: voice_a, voice_b"):
            provider.synthesize("Hello", voice_id="nope")

    @pytest.mark.parametrize("bad_sr", ["not-an-int", {"bad": 1}, True, -1, 0, 2**32])
    @patch("fakoli_speak.providers.anvil.httpx.post")
    def test_gateway_mode_rejects_malformed_sample_rate_as_api_error(
        self, mock_post, monkeypatch, bad_sr
    ):
        monkeypatch.setenv("ANVIL_VOICE_TTS_URL", "http://127.0.0.1:30000/v1")
        monkeypatch.setenv("ANVIL_VOICE_TTS_ROUTE", "tts.local")
        pcm = b"\x00\x01" * 4
        mock_post.return_value = _mock_response(
            json_body={
                "audio_b64": base64.b64encode(pcm).decode("ascii"),
                "sample_rate": bad_sr,
                "voice": "voice_a",
            },
            headers={"content-type": "application/json"},
        )
        provider = AnvilVoiceProvider()
        with pytest.raises(APIError, match="sample_rate"):
            provider.synthesize("Hello")


class TestCliAndFacadeVoiceOverrides:
    @patch("fakoli_speak.cli.tts")
    def test_cmd_speak_forwards_voice_and_provider(self, mock_tts, capsys):
        mock_tts.speak.return_value = {
            "characters": 11,
            "cost_usd": 0.0,
            "voice_id": "voice_b",
            "model_id": "demo-tts",
        }
        args = cli.argparse.Namespace(
            text=["hello", "world"], voice="random", provider="anvil"
        )
        cli.cmd_speak(args)
        mock_tts.speak.assert_called_once_with(
            "hello world", voice_id="random", provider_name="anvil"
        )
        out = capsys.readouterr().out
        assert "voice=voice_b" in out

    @patch("fakoli_speak.cli.tts")
    def test_cmd_voices_json_with_provider(self, mock_tts, capsys):
        mock_tts.list_voices.return_value = [
            {
                "voice_id": "voice_a",
                "name": "Voice A",
                "language": "en-US",
                "gender": "female",
                "description": "",
            }
        ]
        args = cli.argparse.Namespace(provider="anvil", json=True)
        cli.cmd_voices(args)
        mock_tts.list_voices.assert_called_once_with(provider_name="anvil")
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["provider"] == "anvil"
        assert parsed["voices"][0]["voice_id"] == "voice_a"

    def test_speak_rejects_voice_override_on_unsupported_provider(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(playback, "PID_FILE", tmp_path / "playback.json")
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        with patch("fakoli_speak.playback.find_player", return_value=["afplay"]), patch(
            "fakoli_speak.playback.stop"
        ):
            with pytest.raises(TTSError, match="does not support per-call --voice"):
                tts.speak("hello", voice_id="nova", provider_name="openai")
