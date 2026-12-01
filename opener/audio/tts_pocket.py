"""Kyutai Pocket TTS streaming engine with <30ms interruptible PyAudio playback."""

from __future__ import annotations

import asyncio
import re
import threading
from typing import Any

import numpy as np
import pyaudio

from ..config import Settings

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_URL_RE = re.compile(r"https?://\S+")
_CODE_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_CHARS_RE = re.compile(r"[*_~#>]+")
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_for_speech(text: str) -> str:
    """Clean LLM output so Pocket TTS speaks naturally without reading markdown or URLs."""
    s = _CODE_BLOCK_RE.sub(" ", text)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub("", s)
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _MD_CHARS_RE.sub("", s)
    s = s.replace("|", ", ").replace("—", ", ").replace("–", ", ")
    s = _WHITESPACE_RE.sub(" ", s).strip()
    return s


def _chunk_to_int16_pcm(chunk: Any) -> bytes:
    """Convert a Pocket TTS tensor or numpy float32 audio chunk into 16-bit signed PCM bytes."""
    if hasattr(chunk, "detach"):
        arr = chunk.detach().cpu().numpy()
    else:
        arr = np.asarray(chunk)
    arr = arr.reshape(-1)
    if arr.size == 0:
        return b""
    if np.issubdtype(arr.dtype, np.floating):
        arr = np.clip(arr, -1.0, 1.0)
        pcm = (arr * 32767.0).astype(np.int16)
    else:
        pcm = arr.astype(np.int16)
    return pcm.tobytes()


class PocketTTSEngine:
    """Interruptible streaming 24kHz TTS engine backed by Kyutai Pocket TTS."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._model: Any = None
        self._voice_state: Any = None
        self._sample_rate: int = settings.tts_sample_rate
        self._pyaudio: pyaudio.PyAudio | None = None
        self._out_stream: Any = None
        self._stream_lock = threading.Lock()
        self._stop_flag = threading.Event()
        self._speaking = False
        self.voice_label: str = "disabled"

    @property
    def is_ready(self) -> bool:
        return self._model is not None and self._voice_state is not None

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    async def load(self) -> bool:
        """Load Pocket TTS model and voice state in a worker thread."""
        if not self.settings.tts_enabled:
            self.voice_label = "disabled"
            return False
        return await asyncio.to_thread(self._load_sync)

    def _load_sync(self) -> bool:
        try:
            from pocket_tts import TTSModel
        except ImportError:
            self.voice_label = "unavailable (install pocket-tts)"
            return False

        try:
            model = TTSModel.load_model()
        except Exception as exc:
            self.voice_label = f"load failed ({exc})"
            return False

        self._model = model
        self._sample_rate = int(getattr(model, "sample_rate", self.settings.tts_sample_rate))

        prompt = self.settings.resolve_voice_prompt()
        try:
            self._voice_state = model.get_state_for_audio_prompt(prompt)
            self.voice_label = prompt
        except Exception:
            # Fall back to built-in voice (e.g., if custom file is invalid or gated weights unavailable)
            fallback = self.settings.tts_fallback_voice
            try:
                self._voice_state = model.get_state_for_audio_prompt(fallback)
                self.voice_label = f"{fallback} (fallback)"
            except Exception as exc:
                self._model = None
                self._voice_state = None
                self.voice_label = f"voice failed ({exc})"
                return False

        self._pyaudio = pyaudio.PyAudio()
        return True

    def _open_stream(self) -> Any:
        assert self._pyaudio is not None
        # 20ms frame buffer at 24kHz = 480 samples -> allows <30ms barge-in abort
        frames_per_buffer = max(256, int(self._sample_rate * 0.02))
        return self._pyaudio.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=self._sample_rate,
            output=True,
            frames_per_buffer=frames_per_buffer,
        )

    def _close_stream_locked(self) -> None:
        if self._out_stream is not None:
            try:
                self._out_stream.stop_stream()
                self._out_stream.close()
            except Exception:
                pass
            self._out_stream = None

    def stop(self) -> None:
        """Immediately halt audio playback for instant barge-in (<30ms)."""
        self._stop_flag.set()
        self._speaking = False
        with self._stream_lock:
            self._close_stream_locked()

    def _speak_sentence_sync(self, sentence: str, abort_event: asyncio.Event | None) -> bool:
        """Synthesize and play one sentence in 20ms slices. Returns False if interrupted."""
        if not self.is_ready:
            return False

        clean = sanitize_for_speech(sentence)
        if not clean:
            return True

        slice_bytes = int(self._sample_rate * 0.02) * 2  # 20ms * 2 bytes/sample (int16)

        with self._stream_lock:
            if self._stop_flag.is_set() or (abort_event and abort_event.is_set()):
                return False
            if self._out_stream is None:
                self._out_stream = self._open_stream()
            stream = self._out_stream

        try:
            for raw_chunk in self._model.generate_audio_stream(self._voice_state, clean):
                if self._stop_flag.is_set() or (abort_event and abort_event.is_set()):
                    return False

                pcm_bytes = _chunk_to_int16_pcm(raw_chunk)
                if not pcm_bytes:
                    continue

                for offset in range(0, len(pcm_bytes), slice_bytes):
                    if self._stop_flag.is_set() or (abort_event and abort_event.is_set()):
                        return False
                    sub = pcm_bytes[offset : offset + slice_bytes]
                    try:
                        stream.write(sub)
                    except Exception:
                        # Stream was closed by stop() during barge-in
                        return False
        except Exception:
            return False

        return not (self._stop_flag.is_set() or (abort_event and abort_event.is_set()))

    async def speak_stream(
        self,
        sentence_queue: asyncio.Queue[str | None],
        abort_event: asyncio.Event,
        on_start_speaking: Any = None,
    ) -> bool:
        """Consume sentences from queue and stream audio until sentinel None or abort_event."""
        if not self.is_ready:
            # Drain queue cleanly in text-only mode
            while True:
                item = await sentence_queue.get()
                if item is None or abort_event.is_set():
                    break
            return not abort_event.is_set()

        self._stop_flag.clear()
        started = False
        try:
            while True:
                if abort_event.is_set() or self._stop_flag.is_set():
                    return False

                get_task = asyncio.create_task(sentence_queue.get())
                abort_task = asyncio.create_task(abort_event.wait())
                done, pending = await asyncio.wait(
                    {get_task, abort_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                    try:
                        await p
                    except asyncio.CancelledError:
                        pass

                if abort_event.is_set() or self._stop_flag.is_set():
                    return False

                sentence = get_task.result()
                if sentence is None:
                    return True

                if not started:
                    started = True
                    self._speaking = True
                    if on_start_speaking is not None:
                        on_start_speaking()

                completed = await asyncio.to_thread(
                    self._speak_sentence_sync, sentence, abort_event
                )
                if not completed:
                    return False
        finally:
            self._speaking = False
            with self._stream_lock:
                self._close_stream_locked()

    async def speak_text(self, text: str, abort_event: asyncio.Event | None = None) -> bool:
        """Convenience method to speak a single block of text."""
        ev = abort_event or asyncio.Event()
        q: asyncio.Queue[str | None] = asyncio.Queue()
        await q.put(text)
        await q.put(None)
        return await self.speak_stream(q, ev)

    def close(self) -> None:
        self.stop()
        if self._pyaudio is not None:
            try:
                self._pyaudio.terminate()
            except Exception:
                pass
            self._pyaudio = None
