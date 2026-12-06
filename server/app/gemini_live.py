"""Gemini Live transport on Google Cloud (project-authenticated, Application Default Credentials).

Tested against the google-genai 3.7.0 surface: client.aio.live.connect, send_realtime_input,
send_tool_response, and LiveServerMessage fields server_content.{model_turn, interrupted,
turn_complete, input_transcription, output_transcription}, tool_call, tool_call_cancellation,
usage_metadata and go_away.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from google import genai
from google.genai import types

from .config import Settings
from .session import VoiceSession
from .tools import TOOL_SCHEMAS

log = logging.getLogger("petisetgo.live")

INPUT_MIME = "audio/pcm;rate=16000"


class LiveProviderError(Exception):
    pass


def build_config(settings: Settings, instruction: str, session_id: str) -> types.LiveConnectConfig:
    declarations = [
        types.FunctionDeclaration(
            name=t["name"],
            description=t["description"],
            parameters=types.Schema.model_validate(t["parameters"]),
        )
        for t in TOOL_SCHEMAS
    ]
    speech = None
    if settings.gemini_voice:
        speech = types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=settings.gemini_voice)
            )
        )
    transcription = types.AudioTranscriptionConfig() if settings.live_transcription else None
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction=instruction,
        tools=[types.Tool(function_declarations=declarations)],
        speech_config=speech,
        input_audio_transcription=transcription,
        output_audio_transcription=transcription,
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(disabled=False),
            activity_handling=types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
        ),
        context_window_compression=types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow()),
        labels={"app": "petisetgo", "session": session_id.lower()},
    )


def usage_buckets(usage: types.UsageMetadata) -> dict[str, dict[str, int]]:
    """Map Live usage metadata to {"input": {modality: tokens}, "output": {...}} for billing estimates."""
    out: dict[str, dict[str, int]] = {"input": {}, "output": {}}

    def add(direction: str, details: list[types.ModalityTokenCount] | None, total: int | None) -> None:
        counted = 0
        for d in details or []:
            modality = d.modality.value if d.modality is not None else "UNSPECIFIED"
            out[direction][modality] = out[direction].get(modality, 0) + (d.token_count or 0)
            counted += d.token_count or 0
        if total and total > counted:
            out[direction]["UNSPECIFIED"] = out[direction].get("UNSPECIFIED", 0) + total - counted

    add("input", usage.prompt_tokens_details, usage.prompt_token_count)
    add("output", usage.response_tokens_details, usage.response_token_count)
    if usage.thoughts_token_count:
        out["output"]["TEXT"] = out["output"].get("TEXT", 0) + usage.thoughts_token_count
    return out


class GeminiLiveTransport:
    def __init__(self, session: VoiceSession, settings: Settings, instruction: str) -> None:
        self.session = session
        self.settings = settings
        self.instruction = instruction
        self._audio: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=250)
        self._live: Any = None
        self._closed = False
        self.ready = asyncio.Event()
        self._tool_tasks: set[asyncio.Task] = set()

    async def run(self) -> None:
        try:
            client = genai.Client(
                enterprise=True,
                project=self.settings.google_cloud_project,
                location=self.settings.google_cloud_location,
            )
            config = build_config(self.settings, self.instruction, self.session.session_id)
            async with client.aio.live.connect(model=self.settings.gemini_live_model, config=config) as live:
                self._live = live
                self.ready.set()
                await self.session.emit_state()
                sender = asyncio.create_task(self._send_loop())
                try:
                    while not self._closed:
                        async for message in live.receive():
                            await self._handle(message)
                finally:
                    sender.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._closed:
                return
            raise LiveProviderError(f"{type(exc).__name__}: {exc}") from exc

    async def _send_loop(self) -> None:
        while True:
            chunk = await self._audio.get()
            if chunk is None:
                await self._live.send_realtime_input(audio_stream_end=True)
            else:
                await self._live.send_realtime_input(audio=types.Blob(data=chunk, mime_type=INPUT_MIME))

    async def send_audio(self, pcm16k: bytes) -> None:
        if not self.ready.is_set():
            return
        if self._audio.full():
            self._audio.get_nowait()
        self._audio.put_nowait(pcm16k)

    async def end_audio_stream(self) -> None:
        if self.ready.is_set():
            self._audio.put_nowait(None)

    async def send_text(self, text: str) -> None:
        if self._live is not None:
            await self._live.send_realtime_input(text=text)

    async def close(self) -> None:
        self._closed = True
        for task in list(self._tool_tasks):
            task.cancel()

    async def _handle(self, message: types.LiveServerMessage) -> None:
        if message.usage_metadata is not None:
            await self.session.on_usage(usage_buckets(message.usage_metadata))
        if message.go_away is not None:
            await self.session._safe_emit(
                {"type": "warning", "code": "provider_go_away", "time_left": message.go_away.time_left}
            )
        if message.tool_call is not None and message.tool_call.function_calls:
            # Tools run in their own task so transcription events keep flowing while post_receipt
            # waits briefly for the worker's confirmation transcript.
            task = asyncio.create_task(self._run_tools(message.tool_call.function_calls))
            self._tool_tasks.add(task)
            task.add_done_callback(self._tool_tasks.discard)
        if message.tool_call_cancellation is not None:
            await self.session.on_tool_cancel(list(message.tool_call_cancellation.ids or []))
        content = message.server_content
        if content is None:
            return
        if content.interrupted:
            await self.session.on_model_interrupted("provider")
        if content.input_transcription is not None and content.input_transcription.text:
            await self.session.on_user_text(content.input_transcription.text, "speech")
        if content.output_transcription is not None and content.output_transcription.text:
            await self.session.on_model_transcript(content.output_transcription.text)
        if content.model_turn is not None:
            for part in content.model_turn.parts or []:
                if part.inline_data is not None and part.inline_data.data:
                    await self.session.on_model_audio(part.inline_data.data)
        if content.turn_complete:
            await self.session.on_model_turn_complete()

    async def _run_tools(self, calls: list[types.FunctionCall]) -> None:
        responses = []
        for call in calls:
            result = await self.session.handle_tool_call(
                call.id or "", call.name or "", dict(call.args or {})
            )
            responses.append(types.FunctionResponse(id=call.id, name=call.name, response=result))
        if self._live is not None and not self._closed:
            await self._live.send_tool_response(function_responses=responses)
