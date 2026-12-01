"""Validated configuration loader for Opener v2."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# Project root directory (parent of the `opener` package)
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


@dataclass(slots=True)
class Settings:
    # API Keys
    sarvam_api_key: str = ""
    groq_api_key: str = ""
    hf_token: str = ""

    # LLM
    groq_model: str = "openai/gpt-oss-20b"
    max_history_turns: int = 8

    # Sarvam Realtime STT
    sarvam_ws_url: str = "wss://api.sarvam.ai/speech-to-text-realtime/ws"
    sarvam_model: str = "saaras:v4"
    sarvam_language: str = "auto"
    sarvam_mode: str = "transcribe"
    sarvam_silence_ms: int = 500
    sarvam_min_speech_ms: int = 120
    sarvam_vad_threshold: float = 0.5
    sarvam_high_vad_sensitivity: bool = True

    # Audio capture (16kHz mono 16-bit PCM, 50ms = 800 samples)
    stt_sample_rate: int = 16000
    stt_channels: int = 1
    stt_chunk_samples: int = 800  # 50ms frames @ 16kHz for low-latency VAD
    stt_ping_interval_s: float = 20.0

    # Turn-taking & Echo guard
    turn_grace_ms: int = 250
    speaker_echo_guard: bool = False
    echo_rms_gate: int = 1400

    # Kyutai Pocket TTS
    tts_enabled: bool = True
    tts_voice: str = "voices/my_voice.safetensors"
    tts_fallback_voice: str = "alba"
    tts_sample_rate: int = 24000

    # Chrome CDP
    chrome_cdp_port: int = 9222
    chrome_profile_dir: Path = field(
        default_factory=lambda: Path.home() / ".opener" / "chrome-profile"
    )
    chrome_executable: str = ""

    # Optional standalone MCP HTTP server
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 9000

    @classmethod
    def load(cls, env_path: Path | None = None) -> "Settings":
        load_dotenv(dotenv_path=env_path or (PROJECT_ROOT / ".env"), override=False)

        profile_raw = os.environ.get("OPENER_CHROME_PROFILE_DIR", "").strip()
        profile_dir = (
            Path(profile_raw).expanduser()
            if profile_raw
            else Path.home() / ".opener" / "chrome-profile"
        )

        hf_token = os.environ.get("HF_TOKEN", "").strip()
        if hf_token and "HF_TOKEN" not in os.environ:
            os.environ["HF_TOKEN"] = hf_token

        return cls(
            sarvam_api_key=os.environ.get("SARVAM_API_KEY", "").strip(),
            groq_api_key=os.environ.get("GROQ_API_KEY", "").strip(),
            hf_token=hf_token,
            groq_model=os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b").strip(),
            max_history_turns=_env_int("OPENER_MAX_HISTORY_TURNS", 8),
            sarvam_model=os.environ.get("SARVAM_MODEL", "saaras:v4").strip(),
            sarvam_language=os.environ.get("SARVAM_LANGUAGE", "auto").strip(),
            sarvam_mode=os.environ.get("SARVAM_MODE", "transcribe").strip(),
            sarvam_silence_ms=_env_int("SARVAM_SILENCE_MS", 500),
            sarvam_min_speech_ms=_env_int("SARVAM_MIN_SPEECH_MS", 120),
            sarvam_vad_threshold=_env_float("SARVAM_VAD_THRESHOLD", 0.5),
            sarvam_high_vad_sensitivity=_env_bool("SARVAM_HIGH_VAD_SENSITIVITY", True),
            turn_grace_ms=_env_int("OPENER_TURN_GRACE_MS", 250),
            speaker_echo_guard=_env_bool("OPENER_SPEAKER_ECHO_GUARD", False),
            echo_rms_gate=_env_int("OPENER_ECHO_RMS_GATE", 1400),
            tts_enabled=_env_bool("OPENER_TTS_ENABLED", True),
            tts_voice=os.environ.get("OPENER_TTS_VOICE", "voices/my_voice.safetensors").strip(),
            tts_fallback_voice=os.environ.get("OPENER_TTS_FALLBACK_VOICE", "alba").strip(),
            chrome_cdp_port=_env_int("OPENER_CHROME_CDP_PORT", 9222),
            chrome_profile_dir=profile_dir,
            chrome_executable=os.environ.get("OPENER_CHROME_EXECUTABLE", "").strip(),
            mcp_host=os.environ.get("MCP_HOST", "127.0.0.1").strip(),
            mcp_port=_env_int("MCP_PORT", 9000),
        )

    def resolve_voice_prompt(self) -> str:
        """Resolve configured voice path relative to project root, or fall back to built-in voice."""
        raw = self.tts_voice
        if not raw:
            return self.tts_fallback_voice

        candidate = Path(raw)
        if not candidate.is_absolute():
            project_candidate = PROJECT_ROOT / candidate
            if project_candidate.exists():
                return str(project_candidate)
        if candidate.exists():
            return str(candidate)

        # If it looks like a file path (has a suffix or slash) that doesn't exist yet, fall back
        if candidate.suffix.lower() in {".safetensors", ".wav", ".mp3", ".flac", ".ogg"} or "/" in raw or "\\" in raw:
            return self.tts_fallback_voice

        # Otherwise treat as a built-in Pocket TTS voice name (e.g. "alba")
        return raw

    def require_voice_keys(self) -> None:
        missing = [
            name
            for name, val in (
                ("SARVAM_API_KEY", self.sarvam_api_key),
                ("GROQ_API_KEY", self.groq_api_key),
            )
            if not val
        ]
        if missing:
            raise SystemExit(
                f"Missing {', '.join(missing)} in environment. Add them to .env (see .env.example)."
            )
