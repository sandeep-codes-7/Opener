"""Zero-overlap duplex turn-taking controller with instant barge-in and utterance aggregation."""

from __future__ import annotations

import asyncio
from enum import Enum
from typing import Awaitable, Callable

from ..config import Settings
from .stt_sarvam import STTEvent
from .tts_pocket import PocketTTSEngine


class TurnState(str, Enum):
    IDLE_LISTENING = "LISTENING"
    USER_SPEAKING = "USER SPEAKING"
    TURN_GRACE_WAIT = "LISTENING"
    AGENT_THINKING = "THINKING"
    AGENT_SPEAKING = "LOKI SPEAKING"
    INTERRUPTED = "INTERRUPTED"


TurnHandler = Callable[[str, asyncio.Event, Callable[[], None]], Awaitable[None]]
StatusCallback = Callable[[TurnState, str], None]


class TurnManager:
    """Guarantees strictly one active turn at a time, instant barge-in, and multi-clause merging."""

    def __init__(
        self,
        settings: Settings,
        tts: PocketTTSEngine,
        on_turn: TurnHandler,
        on_status: StatusCallback | None = None,
    ) -> None:
        self.settings = settings
        self.tts = tts
        self._on_turn = on_turn
        self._on_status = on_status or (lambda _state, _detail: None)

        self.state: TurnState = TurnState.IDLE_LISTENING
        self.latest_partial: str = ""
        self._utterance_buffer: list[str] = []
        self._grace_task: asyncio.Task[None] | None = None
        self._active_turn_task: asyncio.Task[None] | None = None
        self._abort_event: asyncio.Event = asyncio.Event()

    def _set_state(self, new_state: TurnState, detail: str = "") -> None:
        self.state = new_state
        self._on_status(new_state, detail)

    def _cancel_grace_timer(self) -> None:
        if self._grace_task is not None and not self._grace_task.done():
            self._grace_task.cancel()
        self._grace_task = None

    def _trigger_barge_in(self) -> None:
        """Immediately abort in-flight LLM generation and flush speaker output (<30ms)."""
        if self.state in {TurnState.AGENT_THINKING, TurnState.AGENT_SPEAKING}:
            self._abort_event.set()
            self.tts.stop()
            if self._active_turn_task is not None and not self._active_turn_task.done():
                self._active_turn_task.cancel()
            self._set_state(TurnState.INTERRUPTED, "")

    async def handle_stt_event(self, event: STTEvent) -> None:
        kind = event.kind

        if kind == "vad_start":
            self._cancel_grace_timer()
            if self.state in {TurnState.AGENT_THINKING, TurnState.AGENT_SPEAKING}:
                self._trigger_barge_in()
            self._set_state(TurnState.USER_SPEAKING, self.latest_partial)
            return

        if kind == "partial":
            if not event.text:
                return
            self._cancel_grace_timer()
            if self.state in {TurnState.AGENT_THINKING, TurnState.AGENT_SPEAKING}:
                self._trigger_barge_in()
            self.latest_partial = event.text
            preview = " ".join([*self._utterance_buffer, event.text]).strip()
            self._set_state(TurnState.USER_SPEAKING, preview)
            return

        if kind == "vad_end":
            # If we already have buffered final clauses, make sure the grace timer is running
            if self._utterance_buffer and self._grace_task is None:
                self._schedule_grace_flush()
            elif not self._utterance_buffer and self.state == TurnState.USER_SPEAKING:
                self._set_state(TurnState.IDLE_LISTENING, "")
            return

        if kind == "final":
            self.latest_partial = ""
            if event.text:
                if self.state in {TurnState.AGENT_THINKING, TurnState.AGENT_SPEAKING}:
                    self._trigger_barge_in()
                self._utterance_buffer.append(event.text)
                self._schedule_grace_flush()
            elif not self._utterance_buffer and self.state == TurnState.USER_SPEAKING:
                self._set_state(TurnState.IDLE_LISTENING, "")
            return

    def _schedule_grace_flush(self) -> None:
        self._cancel_grace_timer()
        preview = " ".join(self._utterance_buffer).strip()
        self._set_state(TurnState.TURN_GRACE_WAIT, preview)
        self._grace_task = asyncio.create_task(self._grace_wait_and_dispatch())

    async def _grace_wait_and_dispatch(self) -> None:
        try:
            await asyncio.sleep(self.settings.turn_grace_ms / 1000.0)
        except asyncio.CancelledError:
            return

        if not self._utterance_buffer:
            self._set_state(TurnState.IDLE_LISTENING, "")
            return

        full_text = " ".join(self._utterance_buffer).strip()
        self._utterance_buffer.clear()
        self._grace_task = None

        await self._dispatch_turn(full_text)

    async def _dispatch_turn(self, user_text: str) -> None:
        # Ensure any previous turn task has fully stopped before starting a new one
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._abort_event.set()
            self.tts.stop()
            self._active_turn_task.cancel()
            try:
                await self._active_turn_task
            except asyncio.CancelledError:
                pass

        self._abort_event = asyncio.Event()
        abort_ev = self._abort_event
        self._set_state(TurnState.AGENT_THINKING, user_text)

        def _mark_speaking() -> None:
            if not abort_ev.is_set():
                self._set_state(TurnState.AGENT_SPEAKING, "")

        async def _runner() -> None:
            try:
                await self._on_turn(user_text, abort_ev, _mark_speaking)
            except asyncio.CancelledError:
                raise
            finally:
                if not abort_ev.is_set() and self.state in {
                    TurnState.AGENT_THINKING,
                    TurnState.AGENT_SPEAKING,
                }:
                    self._set_state(TurnState.IDLE_LISTENING, "")

        self._active_turn_task = asyncio.create_task(_runner())

    async def shutdown(self) -> None:
        self._cancel_grace_timer()
        self._abort_event.set()
        self.tts.stop()
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
            try:
                await self._active_turn_task
            except asyncio.CancelledError:
                pass
