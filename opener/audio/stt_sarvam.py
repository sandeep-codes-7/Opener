"""Sarvam AI saaras:v4 Realtime STT WebSocket client with VAD events, echo guard, and auto-reconnect."""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass
from typing import Any, Callable, Literal
from urllib.parse import urlencode

import numpy as np
import pyaudio
import websockets

from ..config import Settings

STTEventType = Literal[
    "vad_start",
    "vad_end",
    "partial",
    "final",
    "connected",
    "disconnected",
    "error",
]


@dataclass(slots=True)
class STTEvent:
    kind: STTEventType
    text: str = ""
    raw: dict[str, Any] | None = None


def _extract_text(payload: dict[str, Any]) -> str:
    return str(payload.get("text") or payload.get("transcript") or "").strip()


def _pcm16_rms(chunk: bytes) -> float:
    if not chunk:
        return 0.0
    samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples * samples)))


class SarvamRealtimeSTT:
    """Streams 50ms 16kHz PCM frames to Sarvam saaras:v4 and emits normalized STTEvents."""

    def __init__(
        self,
        settings: Settings,
        event_queue: asyncio.Queue[STTEvent],
        is_agent_speaking: Callable[[], bool] | None = None,
    ) -> None:
        self.settings = settings
        self.event_queue = event_queue
        self._is_agent_speaking = is_agent_speaking or (lambda: False)
        self._pyaudio: pyaudio.PyAudio | None = None
        self._mic_stream: Any = None
        self._ws: Any = None
        self._stop_event = asyncio.Event()

    def _build_ws_url(self) -> str:
        params: dict[str, str] = {
            "language_code": self.settings.sarvam_language,
            "model": self.settings.sarvam_model,
            "mode": self.settings.sarvam_mode,
            "endpointing": "vad",
            "encoding": "linear16",
            "sample_rate": str(self.settings.stt_sample_rate),
            "stream_type": "fast",
            "high_vad_sensitivity": "true" if self.settings.sarvam_high_vad_sensitivity else "false",
            "silence_duration_ms": str(self.settings.sarvam_silence_ms),
            "min_speech_duration_ms": str(self.settings.sarvam_min_speech_ms),
        }
        return f"{self.settings.sarvam_ws_url}?{urlencode(params)}"

    def _open_mic(self) -> None:
        if self._pyaudio is None:
            self._pyaudio = pyaudio.PyAudio()
        if self._mic_stream is None:
            self._mic_stream = self._pyaudio.open(
                format=pyaudio.paInt16,
                channels=self.settings.stt_channels,
                rate=self.settings.stt_sample_rate,
                input=True,
                frames_per_buffer=self.settings.stt_chunk_samples,
            )

    def _close_mic(self) -> None:
        if self._mic_stream is not None:
            try:
                self._mic_stream.stop_stream()
                self._mic_stream.close()
            except Exception:
                pass
            self._mic_stream = None
        if self._pyaudio is not None:
            try:
                self._pyaudio.terminate()
            except Exception:
                pass
            self._pyaudio = None

    async def update_config(self, **kwargs: Any) -> None:
        """Send a dynamic mid-call config.update frame over the active Sarvam WebSocket."""
        ws = self._ws
        if ws is None:
            return
        payload = {"event": "config.update", **kwargs}
        try:
            await ws.send(json.dumps(payload))
        except Exception:
            pass

    async def _send_audio_loop(self, ws: Any) -> None:
        assert self._mic_stream is not None
        silence_frame = b"\x00" * (self.settings.stt_chunk_samples * 2)
        chunk_samples = self.settings.stt_chunk_samples
        echo_guard = self.settings.speaker_echo_guard
        rms_gate = float(self.settings.echo_rms_gate)

        while not self._stop_event.is_set():
            chunk = await asyncio.to_thread(self._mic_stream.read, chunk_samples, False)
            # Optional speaker echo guard: suppress quiet speaker bleed while agent speaks,
            # but let louder real user speech pass through for instant barge-in.
            if echo_guard and self._is_agent_speaking():
                if _pcm16_rms(chunk) < rms_gate:
                    chunk = silence_frame

            payload = {
                "event": "audio_input",
                "audio": base64.b64encode(chunk).decode("ascii"),
            }
            await ws.send(json.dumps(payload))

    async def _receive_loop(self, ws: Any) -> None:
        async for raw in ws:
            if self._stop_event.is_set():
                break
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue

            event_type = data.get("event")
            if event_type == "error" or ("error" in data and event_type is None):
                err = data.get("error", data)
                await self.event_queue.put(STTEvent(kind="error", text=str(err), raw=data))
                if isinstance(err, dict) and err.get("is_fatal"):
                    break
                continue

            if event_type == "vad.speech_start":
                await self.event_queue.put(STTEvent(kind="vad_start", raw=data))
            elif event_type == "vad.speech_end":
                await self.event_queue.put(STTEvent(kind="vad_end", raw=data))
            elif event_type == "transcript.partial":
                await self.event_queue.put(
                    STTEvent(kind="partial", text=_extract_text(data), raw=data)
                )
            elif event_type == "transcript.final":
                await self.event_queue.put(
                    STTEvent(kind="final", text=_extract_text(data), raw=data)
                )

    async def _keepalive_loop(self, ws: Any) -> None:
        interval = self.settings.stt_ping_interval_s
        while not self._stop_event.is_set():
            await asyncio.sleep(interval)
            await ws.send(json.dumps({"event": "ping"}))

    async def run(self) -> None:
        """Connect to Sarvam Realtime STT and stream audio with exponential-backoff auto-reconnect."""
        self._open_mic()
        backoff_s = 1.0
        headers = {"api-subscription-key": self.settings.sarvam_api_key}
        ws_url = self._build_ws_url()

        try:
            while not self._stop_event.is_set():
                try:
                    async with websockets.connect(ws_url, additional_headers=headers) as ws:
                        self._ws = ws
                        backoff_s = 1.0
                        await self.event_queue.put(STTEvent(kind="connected"))

                        tasks = [
                            asyncio.create_task(self._receive_loop(ws)),
                            asyncio.create_task(self._send_audio_loop(ws)),
                            asyncio.create_task(self._keepalive_loop(ws)),
                        ]
                        done, pending = await asyncio.wait(
                            tasks, return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        for task in done:
                            exc = task.exception()
                            if exc and not isinstance(exc, asyncio.CancelledError):
                                raise exc
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    await self.event_queue.put(
                        STTEvent(kind="disconnected", text=f"{exc} (reconnecting in {backoff_s:.0f}s)")
                    )
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=backoff_s)
                    except asyncio.TimeoutError:
                        pass
                    backoff_s = min(backoff_s * 2.0, 8.0)
                finally:
                    self._ws = None
        finally:
            self._close_mic()

    def stop(self) -> None:
        self._stop_event.set()
