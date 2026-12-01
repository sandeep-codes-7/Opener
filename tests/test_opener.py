"""Automated unit & smoke tests for Opener v2."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from fastmcp import Client

from opener.agent.orchestrator import SentenceAccumulator
from opener.audio.stt_sarvam import STTEvent
from opener.audio.tts_pocket import sanitize_for_speech
from opener.audio.turn_manager import TurnManager, TurnState
from opener.config import Settings
from opener.tools.apps import close_app
from opener.tools.chrome_cdp import _normalize_url
from opener.tools.server import mcp
from opener.tools.system import manage_window


def test_mcp_in_process_tool_registry() -> None:
    async def _run() -> set[str]:
        async with Client(mcp) as client:
            tools = await client.list_tools()
            return {t.name for t in tools}

    names = asyncio.run(_run())
    expected = {
        "open_app",
        "close_app",
        "manage_window",
        "system_control",
        "chrome_open",
        "chrome_tabs",
        "chrome_read",
        "chrome_act",
    }
    assert expected.issubset(names), f"Missing tools: {expected - names}"


def test_close_app_blocks_protected_os_processes() -> None:
    for blocked in ("explorer", "explorer.exe", "File Explorer", "dwm.exe", "lsass.exe"):
        res = close_app(blocked)
        assert "Blocked" in res, f"Expected block for {blocked}, got: {res}"


def test_manage_window_list_works() -> None:
    output = manage_window("list")
    assert isinstance(output, str)
    assert len(output) > 0


def test_chrome_normalize_url_encoding() -> None:
    yt = _normalize_url("lofi beats & chill", site="youtube")
    assert yt.startswith("https://www.youtube.com/results?search_query=")
    assert "%26" in yt  # '&' properly encoded

    g = _normalize_url("fastmcp python & groq", site="google")
    assert g.startswith("https://www.google.com/search?q=")
    assert "%26" in g

    bare = _normalize_url("github.com/kyutai-labs/pocket-tts")
    assert bare == "https://github.com/kyutai-labs/pocket-tts"

    direct = _normalize_url("https://example.com/a?x=1&y=2")
    assert direct == "https://example.com/a?x=1&y=2"


def test_sanitize_for_speech() -> None:
    raw = "**Done!** Opened [YouTube](https://youtube.com) — check `chrome_tabs` now."
    clean = sanitize_for_speech(raw)
    assert "**" not in clean
    assert "https://" not in clean
    assert "`" not in clean
    assert "YouTube" in clean


def test_sentence_accumulator() -> None:
    acc = SentenceAccumulator()
    out: list[str] = []
    for tok in ["Hello ", "there. ", "How ", "are you? ", "Opening Chrome"]:
        out.extend(acc.feed(tok))
    tail = acc.flush()
    if tail:
        out.append(tail)
    assert out == ["Hello there.", "How are you?", "Opening Chrome"]


def test_turn_manager_multi_clause_merge_and_barge_in() -> None:
    async def _run() -> None:
        settings = Settings(turn_grace_ms=60)
        fake_tts = MagicMock()
        fake_tts.stop = MagicMock()

        received_turns: list[str] = []
        turn_started = asyncio.Event()
        turn_aborted = asyncio.Event()

        async def _handler(text: str, abort_ev: asyncio.Event, mark_speaking) -> None:
            received_turns.append(text)
            mark_speaking()
            turn_started.set()
            try:
                await asyncio.wait_for(abort_ev.wait(), timeout=2.0)
                turn_aborted.set()
            except asyncio.TimeoutError:
                pass

        tm = TurnManager(settings=settings, tts=fake_tts, on_turn=_handler)

        # Clause 1 arrives, then user resumes speaking within grace window -> Clause 2 merges!
        await tm.handle_stt_event(STTEvent(kind="vad_start"))
        await tm.handle_stt_event(STTEvent(kind="final", text="Open Chrome"))
        await asyncio.sleep(0.02)
        await tm.handle_stt_event(STTEvent(kind="vad_start"))
        await tm.handle_stt_event(STTEvent(kind="final", text="and search for FastMCP docs"))

        await asyncio.wait_for(turn_started.wait(), timeout=1.0)
        assert received_turns == ["Open Chrome and search for FastMCP docs"]
        assert tm.state == TurnState.AGENT_SPEAKING

        # Now user interrupts (barge-in) while agent is speaking
        await tm.handle_stt_event(STTEvent(kind="vad_start"))
        fake_tts.stop.assert_called()
        assert tm.state == TurnState.USER_SPEAKING

        await tm.shutdown()

    asyncio.run(_run())
