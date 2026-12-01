"""Interactive CLI utility to record or import your voice and compile a Pocket TTS .safetensors state."""

from __future__ import annotations

import argparse
import os
import sys
import time
import wave
from pathlib import Path

import numpy as np
import pyaudio

from opener.config import PROJECT_ROOT, Settings

CALIBRATION_PARAGRAPH = (
    "Hey there, this is Loki, your Windows voice assistant. "
    "I can open your apps, search the web, control tabs, and answer questions "
    "while keeping our conversation fast, natural, and clear."
)

RECORD_RATE = 24000
RECORD_CHANNELS = 1
RECORD_CHUNK = 1024


def _trim_and_normalize(samples: np.ndarray, sample_rate: int) -> np.ndarray:
    """Trim leading/trailing silence and peak-normalize audio to -1 dBFS."""
    if samples.size == 0:
        return samples

    float_audio = samples.astype(np.float32) / 32768.0
    # Frame-wise RMS silence trim (20ms frames)
    frame_len = max(1, int(sample_rate * 0.02))
    threshold = 0.015
    n_frames = len(float_audio) // frame_len

    start_idx = 0
    end_idx = len(float_audio)

    for i in range(n_frames):
        frame = float_audio[i * frame_len : (i + 1) * frame_len]
        if float(np.sqrt(np.mean(frame * frame))) > threshold:
            start_idx = max(0, (i - 2) * frame_len)
            break

    for i in range(n_frames - 1, -1, -1):
        frame = float_audio[i * frame_len : (i + 1) * frame_len]
        if float(np.sqrt(np.mean(frame * frame))) > threshold:
            end_idx = min(len(float_audio), (i + 3) * frame_len)
            break

    trimmed = float_audio[start_idx:end_idx] if end_idx > start_idx else float_audio

    # Peak normalize to ~0.89 (-1 dBFS)
    peak = float(np.max(np.abs(trimmed))) if trimmed.size else 0.0
    if peak > 1e-4:
        trimmed = trimmed * (0.89 / peak)

    return np.clip(trimmed * 32767.0, -32768, 32767).astype(np.int16)


def _save_wav(path: Path, samples: np.ndarray, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(RECORD_CHANNELS)
        wf.setsampwidth(2)  # int16
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())


def _play_wav(path: Path) -> None:
    p = pyaudio.PyAudio()
    try:
        with wave.open(str(path), "rb") as wf:
            stream = p.open(
                format=p.get_format_from_width(wf.getsampwidth()),
                channels=wf.getnchannels(),
                rate=wf.getframerate(),
                output=True,
            )
            data = wf.readframes(1024)
            while data:
                stream.write(data)
                data = wf.readframes(1024)
            stream.stop_stream()
            stream.close()
    finally:
        p.terminate()


def record_voice_sample(output_wav: Path, seconds: int = 12) -> Path:
    print("\n--- Voice Calibration Script ---")
    print(f'Read this aloud clearly at a normal pace ({seconds} seconds):\n')
    print(f'  "{CALIBRATION_PARAGRAPH}"\n')
    input("Press Enter when you are ready to start recording...")

    for countdown in (3, 2, 1):
        print(f"Recording in {countdown}...", end="\r", flush=True)
        time.sleep(0.8)
    print("● RECORDING NOW — speak clearly!          ")

    p = pyaudio.PyAudio()
    frames: list[bytes] = []
    try:
        stream = p.open(
            format=pyaudio.paInt16,
            channels=RECORD_CHANNELS,
            rate=RECORD_RATE,
            input=True,
            frames_per_buffer=RECORD_CHUNK,
        )
        total_chunks = int(RECORD_RATE / RECORD_CHUNK * seconds)
        for i in range(total_chunks):
            frames.append(stream.read(RECORD_CHUNK, exception_on_overflow=False))
            elapsed = (i + 1) * RECORD_CHUNK / RECORD_RATE
            print(f"  Recorded {elapsed:4.1f}s / {seconds}.0s", end="\r", flush=True)
        stream.stop_stream()
        stream.close()
    finally:
        p.terminate()

    print("\nRecording complete. Trimming silence and normalizing...")
    raw_samples = np.frombuffer(b"".join(frames), dtype=np.int16)
    cleaned = _trim_and_normalize(raw_samples, RECORD_RATE)
    _save_wav(output_wav, cleaned, RECORD_RATE)
    duration = len(cleaned) / RECORD_RATE
    print(f"Saved cleaned sample ({duration:.1f}s) to {output_wav}")
    return output_wav


def compile_voice_state(audio_path: Path, output_safetensors: Path) -> None:
    settings = Settings.load()
    if settings.hf_token:
        os.environ["HF_TOKEN"] = settings.hf_token

    try:
        from pocket_tts import TTSModel, export_model_state
    except ImportError as exc:
        raise SystemExit(
            "pocket-tts is not installed. Run `uv sync` to install dependencies."
        ) from exc

    print(f"\nLoading Kyutai Pocket TTS model...")
    try:
        model = TTSModel.load_model()
        print(f"Extracting voice conditioning state from {audio_path}...")
        voice_state = model.get_state_for_audio_prompt(str(audio_path))
    except Exception as exc:
        msg = str(exc)
        if "401" in msg or "403" in msg or "gated" in msg.lower():
            print(
                "\n[Hugging Face Auth Required]\n"
                "Kyutai's voice-cloning weights (kyutai/pocket-tts) are gated on Hugging Face.\n"
                "1. Accept the license at https://huggingface.co/kyutai/pocket-tts\n"
                "2. Add HF_TOKEN=hf_... to your .env file (or run `huggingface-cli login`).\n"
            )
        raise SystemExit(f"Voice cloning failed: {exc}") from exc

    output_safetensors.parent.mkdir(parents=True, exist_ok=True)
    export_model_state(voice_state, str(output_safetensors))
    print(f"\nSuccess! Exported fast voice state to: {output_safetensors}")
    print("Opener will load this voice automatically in <50ms at startup.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Clone your voice into a fast Pocket TTS .safetensors state for Opener."
    )
    parser.add_argument(
        "--file",
        type=Path,
        default=None,
        help="Path to an existing clean .wav or .mp3 voice sample.",
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="Record a new voice sample directly from your microphone.",
    )
    parser.add_argument(
        "--seconds",
        type=int,
        default=12,
        help="Recording duration in seconds when using --record (default: 12).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "voices" / "my_voice.safetensors",
        help="Output .safetensors path (default: voices/my_voice.safetensors).",
    )
    args = parser.parse_args()

    audio_source: Path | None = args.file
    if audio_source is None and not args.record:
        print("Opener Voice Cloner (Kyutai Pocket TTS)")
        print("  1. Record a 12-second sample from your microphone")
        print("  2. Import an existing .wav / .mp3 voice file")
        choice = input("\nSelect an option [1/2]: ").strip()
        if choice == "2":
            raw_path = input("Enter path to your audio file: ").strip().strip('"')
            audio_source = Path(raw_path).expanduser()
        else:
            args.record = True

    if args.record:
        raw_wav = PROJECT_ROOT / "voices" / "my_voice_raw.wav"
        audio_source = record_voice_sample(raw_wav, seconds=args.seconds)
        preview = input("Play back your recording to verify quality? [y/N]: ").strip().lower()
        if preview == "y":
            _play_wav(audio_source)
            confirm = input("Proceed to compile this voice? [Y/n]: ").strip().lower()
            if confirm == "n":
                print("Cancelled. Re-run clone_voice.py to record again.")
                sys.exit(0)

    assert audio_source is not None
    if not audio_source.exists():
        raise SystemExit(f"Audio file not found: {audio_source}")

    compile_voice_state(audio_source, args.output)


if __name__ == "__main__":
    main()
