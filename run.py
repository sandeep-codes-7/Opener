"""Unified single-command entrypoint for Opener v2 (in-process FastMCP + Full-Duplex Voice Agent)."""

from __future__ import annotations

import argparse
import asyncio
import sys

from opener.agent.orchestrator import AgentOrchestrator
from opener.audio.stt_sarvam import STTEvent, SarvamRealtimeSTT
from opener.audio.tts_pocket import PocketTTSEngine
from opener.audio.turn_manager import TurnManager, TurnState
from opener.config import Settings

# Enable ANSI escape sequences on Windows terminals
if sys.platform == "win32":
    import ctypes

    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


_STATUS_STYLES: dict[TurnState, str] = {
    TurnState.IDLE_LISTENING: "\033[90m○ LISTENING\033[0m",
    TurnState.USER_SPEAKING: "\033[92m● USER SPEAKING\033[0m",
    TurnState.TURN_GRACE_WAIT: "\033[96m○ LISTENING\033[0m",
    TurnState.AGENT_THINKING: "\033[93m◐ THINKING\033[0m",
    TurnState.AGENT_SPEAKING: "\033[95m◉ LOKI SPEAKING\033[0m",
    TurnState.INTERRUPTED: "\033[91m⚡ INTERRUPTED\033[0m",
}


class LiveTerminalUI:
    """Clean single-line live status bar that coexists cleanly with scrolling logs."""

    def __init__(self) -> None:
        self._state = TurnState.IDLE_LISTENING
        self._detail = ""

    def log(self, message: str) -> None:
        print(f"\r\033[K{message}")
        self.render()

    def set_status(self, state: TurnState, detail: str = "") -> None:
        self._state = state
        self._detail = detail
        self.render()

    def render(self) -> None:
        badge = _STATUS_STYLES.get(self._state, self._state.value)
        detail = f"  {self._detail[:90]}" if self._detail else ""
        print(f"\r\033[K[{badge}]{detail}", end="", flush=True)


async def run_text_mode(settings: Settings, no_tts: bool) -> None:
    if not settings.groq_api_key:
        raise SystemExit("Missing GROQ_API_KEY in .env.")
    if no_tts:
        settings.tts_enabled = False

    tts = PocketTTSEngine(settings)
    if settings.tts_enabled:
        print("[TTS] Loading Kyutai Pocket TTS...")
        await tts.load()
        print(f"[TTS] Voice: {tts.voice_label}")

    try:
        async with AgentOrchestrator(settings, tts) as orchestrator:
            print(f"[MCP] In-process tools ready: {', '.join(orchestrator.tool_names)}")
            print("Type a command and press Enter (type 'exit' to quit).\n")
            while True:
                try:
                    user_text = await asyncio.to_thread(input, "You> ")
                except (EOFError, KeyboardInterrupt):
                    break
                user_text = user_text.strip()
                if not user_text:
                    continue
                if user_text.lower() in {"exit", "quit"}:
                    break
                abort_ev = asyncio.Event()
                await orchestrator.handle_turn(user_text, abort_ev, lambda: None)
    finally:
        tts.close()


async def run_voice_mode(settings: Settings, no_tts: bool, echo_guard: bool) -> None:
    settings.require_voice_keys()
    if no_tts:
        settings.tts_enabled = False
    if echo_guard:
        settings.speaker_echo_guard = True

    ui = LiveTerminalUI()
    tts = PocketTTSEngine(settings)

    if settings.tts_enabled:
        ui.log("[TTS] Loading Kyutai Pocket TTS...")
        ready = await tts.load()
        if ready:
            ui.log(f"[TTS] Ready ({tts.voice_label})")
        else:
            ui.log(f"[TTS] Running in text-only mode ({tts.voice_label})")

    event_queue: asyncio.Queue[STTEvent] = asyncio.Queue()
    stt = SarvamRealtimeSTT(
        settings=settings,
        event_queue=event_queue,
        is_agent_speaking=lambda: tts.is_speaking,
    )

    try:
        async with AgentOrchestrator(settings, tts, on_log=ui.log) as orchestrator:
            ui.log(f"[MCP] In-process tools ready: {', '.join(orchestrator.tool_names)}")
            ui.log(
                f"[Config] Model={settings.groq_model} | STT={settings.sarvam_model} "
                f"| EchoGuard={'ON' if settings.speaker_echo_guard else 'OFF'}"
            )

            turn_manager = TurnManager(
                settings=settings,
                tts=tts,
                on_turn=orchestrator.handle_turn,
                on_status=ui.set_status,
            )

            stt_task = asyncio.create_task(stt.run())
            try:
                while True:
                    event = await event_queue.get()
                    if event.kind == "connected":
                        ui.log("[STT] Sarvam realtime connected. Speak anytime — interrupt Loki freely.")
                        ui.set_status(TurnState.IDLE_LISTENING)
                    elif event.kind == "disconnected":
                        ui.log(f"[STT] Disconnected: {event.text}")
                    elif event.kind == "error":
                        ui.log(f"[STT Error] {event.text}")
                    else:
                        await turn_manager.handle_stt_event(event)
            except asyncio.CancelledError:
                pass
            finally:
                stt.stop()
                stt_task.cancel()
                await asyncio.gather(stt_task, return_exceptions=True)
                await turn_manager.shutdown()
    finally:
        tts.close()
        print("\r\033[K[Opener] Stopped.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Opener v2 — Full-Duplex Windows Voice Assistant")
    parser.add_argument("--no-tts", action="store_true", help="Disable Pocket TTS audio output.")
    parser.add_argument(
        "--echo-guard",
        action="store_true",
        help="Enable RMS speaker echo guard (recommended when using open laptop speakers).",
    )
    parser.add_argument(
        "--text",
        action="store_true",
        help="Run in interactive text mode instead of microphone voice mode.",
    )
    args = parser.parse_args()

    settings = Settings.load()
    try:
        if args.text:
            asyncio.run(run_text_mode(settings, no_tts=args.no_tts))
        else:
            asyncio.run(
                run_voice_mode(settings, no_tts=args.no_tts, echo_guard=args.echo_guard)
            )
    except KeyboardInterrupt:
        print("\r\033[K[Opener] Stopped.")


if __name__ == "__main__":
    main()
