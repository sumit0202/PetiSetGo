"""Live audio smoke test against Gemini Live on Google Cloud (needs real credentials).

    gcloud auth application-default login
    uv run python -m app.live_smoke --project YOUR_PROJECT [--wav clip_16k_mono.wav] [--barge-in]

Steps checked, with timings, against GEMINI_LIVE_MODEL in GOOGLE_CLOUD_LOCATION:
  1. connect with Application Default Credentials
  2. send one user turn (a 16 kHz mono PCM16 WAV if given, otherwise text) asking for PO 1042
  3. receive a lookup_order tool call and answer it in the same session
  4. receive native audio (24 kHz PCM16) after the tool response; saved to live_smoke_reply.wav
  5. optional: barge in while the reply plays and expect server_content.interrupted
Writes live_smoke_report.json with model, location, SDK version, UTC date and outcomes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import wave
from datetime import UTC, datetime
from pathlib import Path

import google.genai
from google import genai
from google.genai import types

from .config import get_settings
from .gemini_live import build_config, usage_buckets

ORDER = {
    "ok": True,
    "status": "found",
    "order": {
        "po": "PO-1042",
        "item_name": "Tomatoes",
        "item_name_hi": "tamatar",
        "unit": "crate",
        "expected_qty": 20,
        "status": "open",
    },
}


def read_wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
            raise SystemExit("WAV must be 16 kHz, mono, 16-bit PCM")
        return w.readframes(w.getnframes())


async def run(args: argparse.Namespace) -> dict:
    settings = get_settings()
    project = args.project or settings.google_cloud_project
    model = args.model or settings.gemini_live_model
    location = args.location or settings.google_cloud_location
    settings = settings.model_copy(
        update={
            "gemini_live_model": model,
            "google_cloud_location": location,
            "google_cloud_project": project,
        }
    )
    report: dict = {
        "date_utc": datetime.now(UTC).isoformat(),
        "sdk": f"google-genai {google.genai.__version__}",
        "project": project,
        "model": model,
        "location": location,
        "input": "wav" if args.wav else "text",
        "steps": {},
        "ok": False,
    }
    instruction = (
        "You help a produce receiver. Use lookup_order to find orders. Reply in one short Hinglish sentence."
    )
    t0 = time.perf_counter()
    client = genai.Client(enterprise=True, project=project, location=location)
    reply = bytearray()
    try:
        async with client.aio.live.connect(
            model=model, config=build_config(settings, instruction, "smoke")
        ) as live:
            report["steps"]["connect_ms"] = round((time.perf_counter() - t0) * 1000)
            sent_at = time.perf_counter()
            if args.wav:
                pcm = read_wav(Path(args.wav)) + bytes(32000)  # 1 s of silence so VAD closes the turn
                for i in range(0, len(pcm), 1280):
                    await live.send_realtime_input(
                        audio=types.Blob(data=pcm[i : i + 1280], mime_type="audio/pcm;rate=16000")
                    )
                    await asyncio.sleep(0.04)
                sent_at = time.perf_counter()
            else:
                await live.send_realtime_input(text="PO one-zero-four-two, tamatar ki delivery. Order dekho.")
            tool_answered = barged = False
            deadline = time.perf_counter() + args.timeout
            while time.perf_counter() < deadline:
                async for msg in live.receive():
                    if msg.usage_metadata:
                        report["usage"] = usage_buckets(msg.usage_metadata)
                    if msg.tool_call and msg.tool_call.function_calls:
                        names = [c.name for c in msg.tool_call.function_calls]
                        report["steps"].setdefault(
                            "tool_call_ms", round((time.perf_counter() - sent_at) * 1000)
                        )
                        report["steps"]["tool_calls"] = names
                        await live.send_tool_response(
                            function_responses=[
                                types.FunctionResponse(
                                    id=c.id,
                                    name=c.name,
                                    response=ORDER
                                    if c.name == "lookup_order"
                                    else {"ok": False, "code": "not_in_smoke_test"},
                                )
                                for c in msg.tool_call.function_calls
                            ]
                        )
                        tool_answered = True
                    content = msg.server_content
                    if content and content.input_transcription and content.input_transcription.text:
                        report.setdefault("input_transcript", "")
                        report["input_transcript"] += content.input_transcription.text
                    if content and content.output_transcription and content.output_transcription.text:
                        report.setdefault("output_transcript", "")
                        report["output_transcript"] += content.output_transcription.text
                    if content and content.model_turn:
                        for part in content.model_turn.parts or []:
                            if part.inline_data and part.inline_data.data:
                                if not reply:
                                    report["steps"]["first_audio_ms"] = round(
                                        (time.perf_counter() - sent_at) * 1000
                                    )
                                    report["steps"]["audio_mime"] = part.inline_data.mime_type
                                reply.extend(part.inline_data.data)
                                if args.barge_in and not barged and tool_answered and len(reply) > 24000:
                                    barged = True
                                    report["steps"]["barge_in_sent_ms"] = round(
                                        (time.perf_counter() - sent_at) * 1000
                                    )
                                    await live.send_realtime_input(text="Ruko, ek second.")
                    if content and content.interrupted:
                        report["steps"]["interrupted_seen"] = True
                    if (
                        content
                        and content.turn_complete
                        and tool_answered
                        and reply
                        and (not args.barge_in or barged)
                    ):
                        deadline = 0
                        break
                if deadline == 0:
                    break
    except Exception as exc:  # noqa: BLE001 - the report must record the failing step
        report["error"] = f"{type(exc).__name__}: {exc}"[:500]
    report["steps"]["reply_audio_bytes"] = len(reply)
    if reply:
        with wave.open("live_smoke_reply.wav", "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(bytes(reply))
    report["ok"] = (
        bool(reply)
        and "lookup_order" in report["steps"].get("tool_calls", [])
        and (not args.barge_in or report["steps"].get("interrupted_seen", False))
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--project")
    parser.add_argument("--model")
    parser.add_argument("--location")
    parser.add_argument("--wav", help="16 kHz mono PCM16 WAV of the worker asking for PO 1042")
    parser.add_argument(
        "--barge-in", action="store_true", help="interrupt the reply and expect an interrupted event"
    )
    parser.add_argument("--timeout", type=float, default=45)
    report = asyncio.run(run(parser.parse_args()))
    Path("live_smoke_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report["ok"] else 1)


if __name__ == "__main__":
    main()
