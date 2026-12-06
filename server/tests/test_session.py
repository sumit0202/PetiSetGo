"""Conversation-level checks: scripted transport + VoiceSession + emulator ledger.

These exercise interruption, read-back eligibility and the server consent gate with the same
session code the live transport uses. They are scripted/emulator evidence, not live audio.
"""

import asyncio
import time

import pytest

from app.recorder import Recorder
from app.scripted import ScriptedTransport
from app.session import VoiceSession
from tests.conftest import stock

pytestmark = pytest.mark.emulator


class Harness:
    def __init__(self, svc, db, actor, site, settings, language="hinglish"):
        self.svc = svc
        self.messages: list[dict] = []
        self.audio_chunks = 0
        self.hold_playback = False
        self.held_turns: list[int] = []

        async def emit(msg):
            self.messages.append(msg)
            if msg["type"] == "turn_complete":
                if self.hold_playback:
                    self.held_turns.append(msg["turn"])
                else:
                    asyncio.ensure_future(self.session.on_client_playback_done(msg["turn"]))

        async def emit_audio(turn, pcm):
            self.audio_chunks += 1

        self.session = VoiceSession(
            service=svc,
            recorder=Recorder(db),
            actor=actor,
            site_id=site,
            mode="scripted",
            language=language,
            settings=settings,
            emit=emit,
            emit_audio=emit_audio,
            model_label="scripted-rehearsal",
        )
        self.transport = ScriptedTransport(self.session, pace=400)
        self.session.transport = self.transport

    async def __aenter__(self):
        await self.session.start()
        self.task = asyncio.create_task(self.transport.run())
        return self

    async def __aexit__(self, *exc):
        await self.transport.close()
        await asyncio.gather(self.task, return_exceptions=True)
        await self.session.close()

    async def say(self, text):
        await self.transport.send_text(text)
        await self.session.on_user_text(text, "text")
        await self.settle()

    async def settle(self, limit_s=15):
        deadline = time.monotonic() + limit_s
        quiet = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            t = self.transport
            busy = (
                (not t._inbox.empty())
                or (t._speaking is not None and not t._speaking.done())
                or self.session.lock.locked()
            )
            quiet = 0 if busy else quiet + 1
            if quiet >= 5:
                return
        raise TimeoutError("session did not settle")

    async def release_playback(self):
        """The client finishes playing the latest held turn."""
        self.hold_playback = False
        if self.held_turns:
            await self.session.on_client_playback_done(self.held_turns[-1])
        self.held_turns = []
        await self.settle()

    def trace_kinds(self):
        return [
            m["event"]["kind"]
            for m in sorted(
                (m for m in self.messages if m["type"] == "trace"), key=lambda m: m["event"]["seq"]
            )
        ]

    def replies(self):
        return [m["text"] for m in self.messages if m["type"] == "transcript" and m["role"] == "model"]


async def test_demo_conversation_with_barge_in(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        await h.say("PO one-zero-four-two, tamatar ki delivery.")
        assert h.session.order["po"] == "PO-1042"
        assert "20 crate expected" in h.replies()[-1]

        h.hold_playback = True
        await h.say("Unnees crate aaye hain, do damaged hain")
        assert h.session.draft["totals"] == {
            "expected": 20,
            "delivered": 19,
            "damaged": 2,
            "available": 17,
            "held": 2,
            "missing": 1,
            "over": 0,
        }
        first_ref = h.session.readback["ref"]
        assert h.session.readback["status"] == "playing" and h.session.model_audible()
        assert stock(svc, site) == (0, 0)

        await h.say("Ruko, do nahi, teen damaged hain")
        assert svc.get_readback(site, first_ref)["status"] in {"interrupted", "superseded"}
        assert (h.session.draft["delivered"], h.session.draft["damaged"], h.session.draft["revision"]) == (
            19,
            3,
            2,
        )
        second_ref = h.session.readback["ref"]
        assert second_ref != first_ref

        stale = await h.session.handle_tool_call("t1", "post_receipt", {"confirmation_ref": first_ref})
        assert stale["code"] in {"readback_interrupted", "readback_superseded"}

        await h.release_playback()
        assert h.session.readback["status"] == "completed"
        assert (
            "16 available" in h.replies()[-1]
            and "3 inspection ke liye hold" in h.replies()[-1]
            and "1 missing" in h.replies()[-1]
        )

        await h.say("Haan, ab sahi hai. Receipt post karo.")
        receipt = h.session.receipt
        assert receipt and receipt["receipt_id"] in h.replies()[-1]
        assert stock(svc, site) == (16, 3)
        assert svc.counts(site)["receipts"] == 1 and svc.counts(site)["cases"] == 1

        kinds = h.trace_kinds()
        order = [
            "tool_call",
            "draft_revision",
            "readback_prepared",
            "interruption",
            "readback_invalidated",
            "draft_revision",
            "readback_prepared",
            "readback_completed",
            "consent",
            "receipt_posted",
        ]
        it = iter(kinds)
        assert all(any(k == want for k in it) for want in order), kinds

        again = await h.session.handle_tool_call("t2", "post_receipt", {"confirmation_ref": second_ref})
        assert again["receipt_id"] == receipt["receipt_id"] and again["idempotent_replay"] is True
        assert svc.counts(site)["receipts"] == 1 and stock(svc, site) == (16, 3)

    trace = Recorder(db).list_trace(site, h.session.session_id)
    assert [e["kind"] for e in trace][-1] == "session_ended"
    assert any(e["kind"] == "receipt_posted" and e["receipt_id"] == receipt["receipt_id"] for e in trace)


async def _to_completed_readback(h, delivered_text="Unnees crate aaye hain, do damaged hain"):
    await h.say("PO 1042")
    await h.say(delivered_text)
    assert h.session.readback["status"] == "completed"
    return h.session.readback["ref"]


async def test_model_request_alone_is_not_consent(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        ref = await _to_completed_readback(h)
        res = await h.session.handle_tool_call("m1", "post_receipt", {"confirmation_ref": ref})
        assert res["code"] == "no_affirmative_turn"
        assert stock(svc, site) == (0, 0) and svc.counts(site)["receipts"] == 0


async def test_nahin_blocks_posting_and_keeps_draft(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        ref = await _to_completed_readback(h)
        await h.say("nahin")
        assert "Kya badalna hai" in h.replies()[-1]
        res = await h.session.handle_tool_call("m1", "post_receipt", {"confirmation_ref": ref})
        assert res["code"] == "consent_not_detected"
        assert h.session.draft["status"] == "open" and stock(svc, site) == (0, 0)


async def test_close_correction_and_confirmation_never_posts_stale_counts(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        ref = await _to_completed_readback(h)
        await asyncio.sleep(0.3)  # past the echo guard: these are the worker's words, not playback tail
        await h.session.on_user_text("haan", "speech")
        await h.session.on_user_text("nahi ruko, chaar damaged", "speech")
        res = await h.session.handle_tool_call("m1", "post_receipt", {"confirmation_ref": ref})
        assert res["code"] == "consent_not_detected"
        rev = h.session.draft["revision"]
        fixed = await h.session.handle_tool_call(
            "m2", "set_draft_counts", {"po": "PO-1042", "expected_revision": rev, "damaged": 4}
        )
        assert fixed["ok"] and fixed["draft"]["damaged"] == 4
        stale = await h.session.handle_tool_call("m3", "post_receipt", {"confirmation_ref": ref})
        assert stale["code"] == "readback_superseded"
        assert svc.counts(site)["receipts"] == 0


async def test_interrupted_readback_then_yes_is_rejected(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        await h.say("PO 1042")
        h.hold_playback = True
        await h.say("Unnees crate aaye hain, do damaged hain")
        ref = h.session.readback["ref"]
        await h.session.on_model_interrupted("provider")
        await h.session.on_user_text("haan", "speech")
        res = await h.session.handle_tool_call("m1", "post_receipt", {"confirmation_ref": ref})
        assert res["code"] == "readback_interrupted"
        assert svc.counts(site)["receipts"] == 0


async def test_unit_clarification(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        await h.say("PO 1042")
        await h.say("Unnees crate aaye")
        assert "Kitne damaged" in h.replies()[-1]
        await h.say("teen kilo damaged")
        assert "3 damaged crate, ya 3 kg?" in h.replies()[-1]
        assert h.session.draft["damaged"] is None
        await h.say("teen crate, kilo nahi")
        assert h.session.draft["damaged"] == 3 and h.session.readback is not None


async def test_english_flow(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings, language="english") as h:
        await h.say("PO one zero four two, tomatoes")
        h.hold_playback = True
        await h.say("Nineteen crates arrived, two damaged")
        await h.say("Wait, not two, three damaged")
        await h.release_playback()
        assert "16 available, 3 held for inspection, 1 missing" in h.replies()[-1]
        await h.say("Yes, that's right. Post it.")
        assert h.session.receipt["totals"]["available"] == 16


async def test_ambiguous_order_asks_to_choose(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        await h.say("tamatar ki delivery")
        assert "PO-1042 ya PO-1047" in h.replies()[-1] and h.session.order is None


async def test_over_delivery_needs_supervisor(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        await h.say("PO 1042")
        await h.say("Bais crate aaye, koi damaged nahi")
        assert h.session.draft["status"] == "needs_review"
        assert "supervisor" in h.replies()[-1].lower() and stock(svc, site) == (0, 0)


async def test_correction_after_posting_goes_to_supervisor(svc, db, site, receiver, settings):
    async with Harness(svc, db, receiver, site, settings) as h:
        await _to_completed_readback(h, "Unnees crate aaye hain, teen damaged hain")
        await h.say("Haan, sahi hai")
        receipt_id = h.session.receipt["receipt_id"]
        await h.say("Ruko, teen nahi, chaar damaged")
        assert "Supervisor" in h.replies()[-1]
        case = svc.get_receipt(receiver, site, receipt_id=receipt_id)["case"]
        assert case["adjustment_requests"][0]["damaged"] == 4
        assert stock(svc, site) == (16, 3)
