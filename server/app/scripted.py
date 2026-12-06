"""Scripted rehearsal transport.

A deterministic, rule-based stand-in for the model. It accepts typed utterances, calls the same
business tools through the same VoiceSession, and plays synthetic tones (not speech) through the
same audio path so playback, barge-in and read-back eligibility are exercised end to end.
Results from this transport are labelled "scripted" everywhere and never count as live audio.
"""

from __future__ import annotations

import array
import asyncio
import math
from functools import lru_cache
from typing import Any

from . import domain
from .session import VoiceSession

RATE = 24000
CHUNK_SAMPLES = 2400  # 100 ms per chunk
DELIVERED_WORDS = {
    "aaye",
    "aaya",
    "aayi",
    "aai",
    "aye",
    "delivered",
    "arrived",
    "came",
    "mile",
    "mila",
    "received",
    "aa",
    "उतरे",
    "आए",
    "आये",
}
DAMAGED_WORDS = {
    "damaged",
    "damage",
    "kharab",
    "kharaab",
    "toote",
    "tute",
    "tuta",
    "toota",
    "broken",
    "sade",
    "sada",
    "खराब",
    "टूटे",
}
NO_DAMAGE_PHRASES = (
    "koi damaged nahi",
    "koi kharab nahi",
    "no damage",
    "none damaged",
    "sab theek",
    "sab sahi",
    "nothing damaged",
    "zero damaged",
)
UNIT_WORDS = {alias: unit for unit, aliases in domain.UNIT_ALIASES.items() for alias in aliases | {unit}}


@lru_cache(maxsize=64)
def _syllable(freq: int, ms: int = 95) -> array.array:
    n = int(RATE * ms / 1000)
    out = array.array("h")
    for i in range(n):
        env = min(1.0, i / 240) * min(1.0, (n - i) / 480)
        t = i / RATE
        s = (
            math.sin(2 * math.pi * freq * t) * 0.6
            + math.sin(2 * math.pi * freq * 2 * t) * 0.25
            + math.sin(2 * math.pi * freq * 3 * t) * 0.1
        )
        out.append(int(s * env * 7000))
    return out


def synth_tones(text: str, max_seconds: float = 7.0) -> bytes:
    """Word-paced tones: an audible placeholder whose length follows the reply text."""
    pcm = array.array("h")
    gap_syll = array.array("h", [0]) * int(RATE * 0.03)
    gap_word = array.array("h", [0]) * int(RATE * 0.07)
    for w_idx, word in enumerate(text.split()):
        for s_idx in range(max(1, min(3, len(word) // 3))):
            freq = 170 + (sum(map(ord, word)) * 7 + s_idx * 31 + w_idx * 13) % 90
            pcm.extend(_syllable(freq))
            pcm.extend(gap_syll)
        pcm.extend(gap_word)
        if len(pcm) > RATE * max_seconds:
            break
    return pcm.tobytes()


class ScriptedAgent:
    """Turns typed utterances into tool calls and short replies, like the live model would."""

    def __init__(self, session: VoiceSession) -> None:
        self.s = session
        self.pending_unit: dict | None = None
        self.calls = 0

    def _say(self, hinglish: str, english: str) -> str:
        return english if self.s.language == "english" else hinglish

    async def _tool(self, name: str, **args: Any) -> dict:
        self.calls += 1
        return await self.s.handle_tool_call(f"scripted-{self.calls}", name, args)

    async def respond(self, text: str) -> str | None:
        tokens = domain.tokenize(text)
        numbers = domain.extract_numbers(text)
        negative = any(t in domain.NEGATIVE_MARKERS for t in tokens)
        po_digits = domain.extract_po_digits(text)
        item = next(
            (
                t
                for t in tokens
                if t in {"tamatar", "tomato", "tomatoes", "टमाटर", "pyaaz", "onion", "onions"}
            ),
            None,
        )
        unit_said = next((UNIT_WORDS[t] for t in tokens if t in UNIT_WORDS), None)

        if self.pending_unit is not None and unit_said:
            pending, self.pending_unit = self.pending_unit, None
            if unit_said == pending["order_unit"]:
                return await self._apply({pending["field"]: pending["value"]}, unit=None)
            return await self._apply({pending["field"]: pending["value"]}, unit=unit_said, confirmed=True)

        if po_digits or (item and not self.s.order):
            found = await self._tool("lookup_order", po=po_digits, item=item)
            status = found.get("status")
            if status == "ambiguous":
                options = " ya ".join(m["po"] for m in found["matches"])
                return self._say(
                    f"Kaunsa order? {options}?",
                    f"Which order: {' or '.join(m['po'] for m in found['matches'])}?",
                )
            if status == "not_found":
                return self._say(
                    "Yeh order nahi mila. PO number dobara batayein?",
                    "I couldn't find that order. Please repeat the PO number.",
                )
            if status == "already_received":
                o = found["order"]
                return self._say(
                    f"{o['po']} pehle hi receive ho chuka hai, receipt {o['receipt_id']}.",
                    f"{o['po']} is already received as {o['receipt_id']}.",
                )
            o = found["order"]
            counts = self._parse_counts(text, numbers, negative, ignore_po=po_digits)
            if counts:
                return await self._apply(counts, unit=unit_said)
            return self._say(
                f"{o['po']}, {o['item_name_hi']}: {o['expected_qty']} {o['unit']} expected. Kitne aaye, kitne damaged?",
                f"{o['po']}, {o['item_name']}: {o['expected_qty']} {o['unit']}s expected. How many arrived and how many are damaged?",
            )

        if not self.s.order:
            return self._say("Pehle PO number batayein.", "Please tell me the PO number first.")

        rb = self.s.readback
        if rb and rb["status"] == "completed" and not negative:
            verdict = domain.classify_consent(text, set(rb["totals"].values()))
            if verdict == "affirm":
                return await self._post(rb["ref"])

        counts = self._parse_counts(text, numbers, negative)
        if counts:
            return await self._apply(counts, unit=unit_said)
        if negative:
            return self._say(
                "Kya badalna hai? Delivered ya damaged?", "What should I change, delivered or damaged?"
            )
        if rb and rb["status"] == "interrupted":
            return await self._readback()
        if self.s.receipt:
            r = self.s.receipt
            return self._say(
                f"Receipt {r['receipt_id']} pehle hi save hai.",
                f"Receipt {r['receipt_id']} is already saved.",
            )
        return self._say(
            "Samjha nahi. Kitne crate aaye aur kitne damaged?",
            "Sorry, I didn't get that. How many crates arrived and how many are damaged?",
        )

    def _parse_counts(
        self, text: str, numbers: list[tuple[int, int]], negative: bool, ignore_po: str | None = None
    ) -> dict:
        tokens = domain.tokenize(text)
        lowered = " ".join(tokens)
        if ignore_po:
            po_positions = {i for i, t in enumerate(tokens) if t in {"po", "p", "o"}}
            # Drop number tokens that spelled the PO digits.
            numbers = [
                (v, i)
                for v, i in numbers
                if not any(0 < i - p <= len(ignore_po) for p in po_positions) and str(v) != ignore_po
            ]
        draft = self.s.draft or {}
        out: dict[str, int] = {}
        if any(p in lowered for p in NO_DAMAGE_PHRASES):
            out["damaged"] = 0
        if negative and len(numbers) >= 2:
            (old, old_i), (new, new_i) = numbers[0], numbers[1]
            field = self._field_near(tokens, new_i) or self._field_near(tokens, old_i)
            if field is None:
                matches = [f for f in ("delivered", "damaged") if draft.get(f) == old]
                field = matches[0] if len(matches) == 1 else None
            if field is not None:
                out[field] = new
                return out
        for value, idx in numbers:
            field = self._field_near(tokens, idx)
            if field and field not in out:
                out[field] = value
        if (
            not out
            and len(numbers) == 1
            and draft.get("delivered") is not None
            and draft.get("damaged") is None
        ):
            out["damaged"] = numbers[0][0]
        if not out and len(numbers) == 1 and draft.get("delivered") is None:
            out["delivered"] = numbers[0][0]
        return out

    @staticmethod
    def _field_near(tokens: list[str], idx: int) -> str | None:
        window = tokens[idx + 1 : idx + 4]
        for t in window:
            if t in DAMAGED_WORDS:
                return "damaged"
            if t in DELIVERED_WORDS:
                return "delivered"
        for t in tokens[max(0, idx - 2) : idx]:
            if t in DAMAGED_WORDS:
                return "damaged"
            if t in {"delivered", "arrived", "received"}:
                return "delivered"
        return None

    async def _apply(self, counts: dict, unit: str | None, confirmed: bool = False) -> str:
        order = self.s.order
        revision = self.s.draft["revision"] if self.s.draft else 0
        res = await self._tool(
            "set_draft_counts",
            po=order["po"],
            expected_revision=revision,
            unit=unit,
            unit_confirmed_by_worker=confirmed,
            **counts,
        )
        if not res.get("ok"):
            code = res.get("code")
            if code == "unit_mismatch":
                field, value = next(iter(counts.items()))
                self.pending_unit = {"field": field, "value": value, "order_unit": res["order_unit"]}
                label = "damaged" if field == "damaged" else "delivered"
                return self._say(
                    f"{value} {label} {res['order_unit']}, ya {value} {res['spoken_unit']}?",
                    f"{value} {label} {res['order_unit']}s, or {value} {res['spoken_unit']}?",
                )
            if code == "damage_exceeds_delivery":
                return self._say(
                    "Damaged, aaye hue se zyada nahi ho sakte. Dobara batayein?",
                    "Damaged can't be more than delivered. Please repeat.",
                )
            if code == "receipt_already_posted":
                req = await self._tool(
                    "request_supervisor_adjustment",
                    receipt_id=res["receipt_id"],
                    note="receiver correction after posting",
                    **counts,
                )
                return self._say(
                    f"Receipt pehle hi post ho chuki hai. Supervisor ko sudhaar bhej diya, case {req.get('case_id')}.",
                    f"The receipt is already posted. I sent the correction to a supervisor, case {req.get('case_id')}.",
                )
            return self._say(
                f"Yeh nahi ho paya: {res.get('message')}", f"That didn't work: {res.get('message')}"
            )
        draft = res["draft"]
        if draft["status"] == "needs_review":
            return self._say(
                f"{draft['delivered']} aaye, order se zyada. Post karne se pehle supervisor review karenge.",
                f"{draft['delivered']} arrived, more than ordered. A supervisor must review before posting.",
            )
        if draft["missing_fields"] == ["damaged"]:
            return self._say(
                f"{draft['delivered']} aaye. Kitne damaged hain?",
                f"{draft['delivered']} arrived. How many are damaged?",
            )
        if draft["missing_fields"] == ["delivered"]:
            return self._say("Kitne crate aaye?", "How many crates arrived?")
        return await self._readback()

    async def _readback(self) -> str:
        res = await self._tool("prepare_readback")
        if not res.get("ok"):
            return self._say(
                f"Read-back nahi ho paya: {res.get('message')}", f"Couldn't read back: {res.get('message')}"
            )
        return res["say"]

    async def _post(self, ref: str) -> str:
        res = await self._tool("post_receipt", confirmation_ref=ref)
        if not res.get("ok"):
            code = res.get("code")
            if code in {"readback_interrupted", "readback_superseded", "readback_expired"}:
                return await self._readback()
            return self._say(
                "Confirm nahi hua. Haan bolein, ya batayein kya badalna hai.",
                "Not confirmed. Say yes, or tell me what to change.",
            )
        rid = res["receipt_id"]
        t = res["totals"]
        if res.get("case_id"):
            return self._say(
                f"Receipt {rid} save ho gayi. {t['available']} available, {t['held']} hold, {t['missing']} missing. Supervisor difference review karenge.",
                f"Receipt {rid} saved. {t['available']} available, {t['held']} held, {t['missing']} missing. A supervisor will review the difference.",
            )
        return self._say(
            f"Receipt {rid} save ho gayi. {t['available']} available.",
            f"Receipt {rid} saved. {t['available']} available.",
        )


class ScriptedTransport:
    def __init__(self, session: VoiceSession, pace: float = 4.0) -> None:
        self.session = session
        self.agent = ScriptedAgent(session)
        self.pace = pace
        self._inbox: asyncio.Queue[str | None] = asyncio.Queue()
        self._speaking: asyncio.Task | None = None
        self._closed = False
        self.ready = asyncio.Event()

    async def run(self) -> None:
        self.ready.set()
        await self.session.emit_state()
        draft = self.session.draft
        if draft and draft["status"] == "open" and not draft["missing_fields"]:
            # A resumed draft must be read back again before it can be confirmed.
            reply = await self.agent._readback()
            self._speaking = asyncio.create_task(self._speak(reply))
        while not self._closed:
            text = await self._inbox.get()
            if text is None:
                break
            reply = await self.agent.respond(text)
            if reply:
                self._speaking = asyncio.create_task(self._speak(reply))

    async def _speak(self, text: str) -> None:
        await self.session.on_model_transcript(text)
        pcm = synth_tones(text)
        step = CHUNK_SAMPLES * 2
        try:
            for i in range(0, len(pcm), step):
                await self.session.on_model_audio(pcm[i : i + step])
                await asyncio.sleep(0.1 / self.pace)
            await self.session.on_model_turn_complete()
        except asyncio.CancelledError:
            pass

    async def send_text(self, text: str) -> None:
        # A new user turn while the assistant is audible is a barge-in, as the provider would report.
        if self.session.model_audible():
            if self._speaking is not None and not self._speaking.done():
                self._speaking.cancel()
            await self.session.on_model_interrupted("scripted_barge_in")
        self._inbox.put_nowait(text)

    async def send_audio(self, pcm16k: bytes) -> None:
        """Microphone audio is not interpreted in rehearsal mode."""

    async def end_audio_stream(self) -> None:
        pass

    async def close(self) -> None:
        self._closed = True
        if self._speaking is not None:
            self._speaking.cancel()
        self._inbox.put_nowait(None)
