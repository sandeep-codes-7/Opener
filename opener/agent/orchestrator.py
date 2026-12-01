"""Streaming Groq LLM orchestrator with in-process FastMCP, parallel tool calls, and rolling memory."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable

from fastmcp import Client
from groq import AsyncGroq

from ..audio.tts_pocket import PocketTTSEngine
from ..config import Settings
from ..tools.server import mcp
from .prompts import SYSTEM_PROMPT

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_MAX_TOOL_ROUNDS = 4
_MAX_TOOL_RESULT_CHARS = 3500


def mcp_tool_to_groq(tool: Any) -> dict[str, Any]:
    schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
    if schema is None:
        schema = {"type": "object", "properties": {}}
    elif hasattr(schema, "model_dump"):
        schema = schema.model_dump(by_alias=True, exclude_none=True)
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": schema,
        },
    }


def format_tool_result(result: Any) -> str:
    text = ""
    if getattr(result, "data", None) is not None:
        if isinstance(result.data, str):
            text = result.data
        else:
            text = json.dumps(result.data, default=str)
    else:
        blocks: list[str] = []
        for block in getattr(result, "content", None) or []:
            t = getattr(block, "text", None)
            if t:
                blocks.append(t)
        if blocks:
            text = "\n".join(blocks)
        elif getattr(result, "structured_content", None):
            text = json.dumps(result.structured_content, default=str)

    if len(text) > _MAX_TOOL_RESULT_CHARS:
        text = text[:_MAX_TOOL_RESULT_CHARS] + "\n... (truncated)"
    return text or "Done."


class SentenceAccumulator:
    """Splits streamed LLM tokens into speakable clauses with minimal first-sentence latency."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, token: str) -> list[str]:
        self._buf += token
        parts = _SENTENCE_SPLIT_RE.split(self._buf)
        if len(parts) <= 1:
            return []
        ready = [p.strip() for p in parts[:-1] if p.strip()]
        self._buf = parts[-1]
        return ready

    def flush(self) -> str | None:
        rem = self._buf.strip()
        self._buf = ""
        return rem or None


class AgentOrchestrator:
    """Coordinates Groq streaming completions, parallel in-process MCP tools, memory, and Pocket TTS."""

    def __init__(
        self,
        settings: Settings,
        tts: PocketTTSEngine,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.tts = tts
        self._log = on_log or print

        self.groq = AsyncGroq(api_key=settings.groq_api_key)
        self.mcp_client = Client(mcp)
        self.groq_tools: list[dict[str, Any]] = []
        self._history: list[dict[str, Any]] = []

    async def __aenter__(self) -> "AgentOrchestrator":
        await self.mcp_client.__aenter__()
        tools = await self.mcp_client.list_tools()
        self.groq_tools = [mcp_tool_to_groq(t) for t in tools]
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.mcp_client.__aexit__(exc_type, exc, tb)

    @property
    def tool_names(self) -> list[str]:
        return [t["function"]["name"] for t in self.groq_tools]

    def _trim_history(self) -> None:
        max_msgs = max(2, self.settings.max_history_turns * 2)
        if len(self._history) > max_msgs:
            self._history = self._history[-max_msgs:]

    async def _call_single_tool(self, tool_call: dict[str, Any]) -> dict[str, Any]:
        fn = tool_call["function"]
        name = fn["name"]
        raw_args = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw_args)
        except json.JSONDecodeError:
            args = {}
        if not isinstance(args, dict):
            args = {}

        self._log(f"[Tool] {name}({json.dumps(args, ensure_ascii=False)})")
        try:
            result = await self.mcp_client.call_tool(name, args)
            content = format_tool_result(result)
        except Exception as exc:
            content = f"Tool error: {exc}"
            self._log(f"[Tool Error] {name}: {exc}")

        return {
            "role": "tool",
            "tool_call_id": tool_call["id"],
            "name": name,
            "content": content,
        }

    async def _stream_completion(
        self,
        messages: list[dict[str, Any]],
        use_tools: bool,
        abort_event: asyncio.Event,
        sentence_queue: asyncio.Queue[str | None] | None,
    ) -> tuple[str, list[dict[str, Any]]]:
        kwargs: dict[str, Any] = {
            "model": self.settings.groq_model,
            "messages": messages,
            "stream": True,
        }
        if use_tools and self.groq_tools:
            kwargs["tools"] = self.groq_tools
            kwargs["tool_choice"] = "auto"

        stream = await self.groq.chat.completions.create(**kwargs)

        text_chunks: list[str] = []
        tool_calls_by_idx: dict[int, dict[str, Any]] = {}
        splitter = SentenceAccumulator()

        async for chunk in stream:
            if abort_event.is_set():
                break
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta

            if delta.tool_calls:
                for tc in delta.tool_calls:
                    idx = tc.index if tc.index is not None else 0
                    entry = tool_calls_by_idx.setdefault(
                        idx,
                        {
                            "id": tc.id or f"call_{idx}",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if tc.id:
                        entry["id"] = tc.id
                    if tc.function:
                        if tc.function.name:
                            entry["function"]["name"] += tc.function.name
                        if tc.function.arguments:
                            entry["function"]["arguments"] += tc.function.arguments

            if delta.content:
                text_chunks.append(delta.content)
                if sentence_queue is not None and not tool_calls_by_idx:
                    for sentence in splitter.feed(delta.content):
                        await sentence_queue.put(sentence)

        if sentence_queue is not None and not tool_calls_by_idx and not abort_event.is_set():
            tail = splitter.flush()
            if tail:
                await sentence_queue.put(tail)

        full_text = "".join(text_chunks).strip()
        ordered_tools = [tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)]
        return full_text, ordered_tools

    async def handle_turn(
        self,
        user_text: str,
        abort_event: asyncio.Event,
        on_speaking_start: Callable[[], None],
    ) -> str:
        """Process one aggregated user turn: parallel tool calls + sentence-pipelined TTS."""
        self._log(f"\n[You]  {user_text}")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            *self._history,
            {"role": "user", "content": user_text},
        ]

        final_reply = ""

        for round_idx in range(_MAX_TOOL_ROUNDS + 1):
            if abort_event.is_set():
                return ""

            allow_tools = round_idx < _MAX_TOOL_ROUNDS
            sentence_queue: asyncio.Queue[str | None] = asyncio.Queue()
            tts_task = asyncio.create_task(
                self.tts.speak_stream(
                    sentence_queue,
                    abort_event,
                    on_start_speaking=on_speaking_start,
                )
            )

            try:
                reply_text, tool_calls = await self._stream_completion(
                    messages=messages,
                    use_tools=allow_tools,
                    abort_event=abort_event,
                    sentence_queue=sentence_queue,
                )
            except asyncio.CancelledError:
                abort_event.set()
                self.tts.stop()
                await sentence_queue.put(None)
                tts_task.cancel()
                raise
            except Exception as exc:
                self._log(f"[LLM Error] {exc}")
                await sentence_queue.put(None)
                await tts_task
                return ""

            await sentence_queue.put(None)

            if abort_event.is_set():
                tts_task.cancel()
                try:
                    await tts_task
                except asyncio.CancelledError:
                    pass
                return ""

            if tool_calls:
                # Cancel/drain the speculative TTS task (nothing was enqueued when tool_calls arrived)
                await tts_task
                messages.append(
                    {
                        "role": "assistant",
                        "content": reply_text or None,
                        "tool_calls": tool_calls,
                    }
                )
                # Execute all tool calls in this turn concurrently
                tool_results = await asyncio.gather(
                    *(self._call_single_tool(tc) for tc in tool_calls)
                )
                messages.extend(tool_results)
                continue

            # Final spoken response — wait for TTS playback to finish (or barge-in)
            final_reply = reply_text
            if final_reply:
                self._log(f"[Loki] {final_reply}")
            await tts_task
            break

        if final_reply and not abort_event.is_set():
            self._history.append({"role": "user", "content": user_text})
            self._history.append({"role": "assistant", "content": final_reply})
            self._trim_history()

        return final_reply
