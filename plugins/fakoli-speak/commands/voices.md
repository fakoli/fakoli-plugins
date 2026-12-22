---
description: List available voices for the active TTS provider
allowed-tools: Bash
---

Run this command to list available voices:

```bash
uv run --frozen --directory "${CLAUDE_PLUGIN_ROOT}" fakoli-speak voices
```

Pass `--provider <name>` (for example `--provider anvil`) or `--json` when requested. Show the output to the user. Tell them they can switch providers by setting `FAKOLI_SPEAK_PROVIDER` in `~/.env`, pass `--voice <voice_id|cycle|random>` on `fakoli-speak speak` (with `anvil`), or set the provider-specific voice env var (e.g. `ANVIL_VOICE_TTS_VOICE`, `ELEVENLABS_VOICE_ID`, `OPENAI_TTS_VOICE`) in `~/.env`.
