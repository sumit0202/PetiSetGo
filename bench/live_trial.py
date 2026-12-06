"""Drive one receiving trial through the app's own voice WebSocket and print a result row.

Live speech (needs a running server with Google Cloud credentials):
    python bench/live_trial.py --mode live --user u-rina --steps po.wav counts.wav "!correction.wav" yes.wav

Protocol check without credentials (scripted rehearsal, typed steps):
    python bench/live_trial.py --mode scripted --user u-rina --steps "PO 1042" "Unnees crate aaye hain, do damaged hain" \
        "!Ruko, do nahi, teen damaged hain" "Haan, sahi hai"

A step starting with "!" is sent as a barge-in about 1.5 s after the next read-back starts playing.
.wav steps (16 kHz mono PCM16) are streamed in real time followed by 1 s of silence; other steps
are sent as typed text. Playback is simulated in real time from the received audio length, and the
client sends playback_done / playback_stopped exactly like the browser does.
Run the server first:  cd server && uv run python -m uvicorn app.main:app --port 8000
"""

from __future__ import annotations

import argparse
import asyncio
import json
import struct
import time
import wave
from pathlib import Path

import websockets


class Trial:
    def __init__(self, ws) -> None:
        self.ws = ws
        self.turn_audio: dict[int, float] = {}
        self.turn_started: dict[int, float] = {}
        self.events: list[dict] = []
        self.state: dict = {}
        self.receipt: dict | None = None
        self.readback_playing = asyncio.Event()
        self.done_turns: set[int] = set()
        self.stopped_turns: set[int] = set()
        self.error: dict | None = None
        self.session: dict = {}

    async def reader(self) -> None:
        async for frame in self.ws:
            if isinstance(frame, bytes):
                turn = struct.unpack("<I", frame[:4])[0]
                self.turn_started.setdefault(turn, time.perf_counter())
                self.turn_audio[turn] = self.turn_audio.get(turn, 0.0) + (len(frame) - 4) / 48000
                continue
            msg = json.loads(frame)
            kind = msg["type"]
            if kind == "session":
                self.session = msg
            elif kind == "state":
                self.state = msg
                if (msg.get("readback") or {}).get("status") == "playing":
                    self.readback_playing.set()
            elif kind == "trace":
                self.events.append(msg["event"])
            elif kind == "turn_complete":
                asyncio.ensure_future(self.finish_playback(msg["turn"]))
            elif kind == "interrupted":
                self.stopped_turns.add(msg["turn"])
            elif kind == "receipt_posted":
                self.receipt = msg
            elif kind == "error":
                self.error = msg

    async def finish_playback(self, turn: int) -> None:
        start = self.turn_started.get(turn, time.perf_counter())
        remaining = self.turn_audio.get(turn, 0.0) - (time.perf_counter() - start)
        if remaining > 0:
            await asyncio.sleep(remaining)
        if turn not in self.stopped_turns:
            self.done_turns.add(turn)
            await self.ws.send(json.dumps({"type": "playback_done", "turn": turn}))

    async def send_step(self, step: str) -> None:
        if step.endswith(".wav"):
            with wave.open(step, "rb") as w:
                pcm = w.readframes(w.getnframes()) + bytes(32000)
            for i in range(0, len(pcm), 1280):
                await self.ws.send(pcm[i : i + 1280])
                await asyncio.sleep(0.04)
        else:
            await self.ws.send(json.dumps({"type": "text", "text": step}))

    async def barge_in(self, step: str) -> None:
        self.readback_playing.clear()
        await asyncio.wait_for(self.readback_playing.wait(), 30)
        await asyncio.sleep(1.5)
        turn = self.state.get("turn", 0)
        self.stopped_turns.add(turn)
        await self.ws.send(json.dumps({"type": "playback_stopped", "turn": turn, "reason": "trial_barge_in"}))
        await self.send_step(step)

    async def wait_quiet(self, seconds: float = 2.5, limit_s: float = 40) -> None:
        deadline = time.perf_counter() + limit_s
        last = len(self.events)
        quiet_since = time.perf_counter()
        while time.perf_counter() < deadline:
            await asyncio.sleep(0.2)
            if len(self.events) != last:
                last, quiet_since = len(self.events), time.perf_counter()
            elif time.perf_counter() - quiet_since > seconds and self.state.get("phase") not in {
                "speaking",
                "reading_back",
            }:
                return


async def main_async(args: argparse.Namespace) -> dict:
    url = (
        f"{args.server}/ws/voice?mode={args.mode}&site={args.site}&user={args.user}&language={args.language}"
    )
    async with websockets.connect(url, origin=args.origin, max_size=2**22) as ws:
        trial = Trial(ws)
        reader = asyncio.create_task(trial.reader())
        started = time.perf_counter()
        steps = list(args.steps)
        for i, step in enumerate(steps):
            if step.startswith("!"):
                continue
            nxt = steps[i + 1] if i + 1 < len(steps) else ""
            if nxt.startswith("!"):
                barge = asyncio.create_task(trial.barge_in(nxt[1:]))
                await trial.send_step(step)
                await barge
            else:
                await trial.send_step(step)
            await trial.wait_quiet()
            if trial.error and trial.error.get("fatal"):
                break
        await ws.send(json.dumps({"type": "stop"}))
        reader.cancel()
    t = (trial.receipt or {}).get("totals", {})
    row = {
        "session_id": trial.session.get("session_id"),
        "transport": trial.session.get("transport"),
        "final": f"{t.get('delivered')}/{t.get('damaged')} -> {t.get('available')}/{t.get('held')}/{t.get('missing')}"
        if t
        else "",
        "receipt_id": (trial.receipt or {}).get("receipt_id", ""),
        "barge_ins": sum(
            1
            for e in trial.events
            if e["kind"] == "readback_invalidated" and "revision" not in str(e.get("reason", ""))
        ),
        "provider_interruptions": sum(1 for e in trial.events if e["kind"] == "interruption"),
        "tool_rejections": sum(1 for e in trial.events if e["kind"] == "tool_result" and not e.get("ok")),
        "clarifications": sum(
            1 for e in trial.events if e["kind"] == "tool_result" and e.get("code") == "unit_mismatch"
        ),
        "elapsed_s": round(time.perf_counter() - started, 1),
        "error": (trial.error or {}).get("message", ""),
    }
    return {"row": row, "events": trial.events}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--server", default="ws://127.0.0.1:8000")
    parser.add_argument("--origin", default="http://localhost:5173")
    parser.add_argument("--mode", choices=["live", "scripted"], default="live")
    parser.add_argument("--site", default="sabzi-depot")
    parser.add_argument("--user", default="u-rina")
    parser.add_argument("--language", default="hinglish")
    parser.add_argument("--steps", nargs="+", required=True)
    parser.add_argument("--out", help="write row + full trace JSON here")
    args = parser.parse_args()
    result = asyncio.run(main_async(args))
    print(json.dumps(result["row"], indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
