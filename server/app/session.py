"""One receiver conversation.

Both transports (Gemini Live and the scripted rehearsal) drive this class, so revision tracking,
read-back playback state, the consent gate and posting are identical in both modes.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from google.cloud import firestore
from pydantic import ValidationError

from . import domain
from .config import Settings
from .errors import DomainError
from .identity import Actor
from .receiving import ReceivingService
from .recorder import Recorder, TraceWriter
from .store import jsonable, short_code, utcnow
from .tools import ARG_MODELS

log = logging.getLogger("petisetgo.session")

# Ignore transcript fragments that arrive this soon after playback ends: they are most likely
# the tail of the assistant's own voice picked up by the microphone.
ECHO_GUARD_S = 0.25
# Same operation ID on every attempt, so a retry can only ever return the one receipt.
POST_RETRIES = 3


class Transport(Protocol):
    async def run(self) -> None: ...
    async def send_audio(self, pcm16k: bytes) -> None: ...
    async def send_text(self, text: str) -> None: ...
    async def end_audio_stream(self) -> None: ...
    async def close(self) -> None: ...


class VoiceSession:
    def __init__(
        self,
        *,
        service: ReceivingService,
        recorder: Recorder,
        actor: Actor,
        site_id: str,
        mode: str,
        language: str,
        settings: Settings,
        emit: Callable[[dict], Awaitable[None]],
        emit_audio: Callable[[int, bytes], Awaitable[None]],
        model_label: str,
    ) -> None:
        self.service = service
        self.recorder = recorder
        self.actor = actor
        self.site_id = site_id
        self.mode = mode
        self.language = language
        self.settings = settings
        self._emit = emit
        self._emit_audio = emit_audio
        self.model_label = model_label
        self.session_id = f"{'LIVE' if mode == 'live' else 'SCR'}-{short_code(6)}"
        self.transport: Transport | None = None

        self.order: dict | None = None
        self.draft: dict | None = None
        self.readback: dict | None = None
        self.receipt: dict | None = None
        self.receipts: list[str] = []

        self.turn = 0
        self.turn_open = False
        self.turn_audio: dict[int, int] = {}
        self.completed_turns: set[int] = set()
        self.interrupted_turns: set[int] = set()
        self.played_turns: set[int] = set()

        self.utterances: list[tuple[float, str, str]] = []
        self._utterance_event = asyncio.Event()
        self._user_buffer: list[str] = []
        self._model_buffer: list[str] = []
        self.lock = asyncio.Lock()
        self.seq = 0
        self.t0 = time.perf_counter()
        self.trace_writer = TraceWriter(recorder, site_id, self.session_id)
        self.usage: dict[str, dict[str, int]] = {"input": {}, "output": {}}
        self.closed = False

    # ------------------------------------------------------------------ lifecycle
    async def start(self, resume_draft_id: str | None = None) -> None:
        self.trace_writer.start()
        await asyncio.to_thread(
            self.recorder.start_session,
            self.site_id,
            self.session_id,
            {
                "mode": self.mode,
                "receiver_uid": self.actor.uid,
                "language": self.language,
                "model": self.model_label,
                "receipts": [],
            },
        )
        self._trace("session_started", mode=self.mode, model=self.model_label, language=self.language)
        if resume_draft_id:
            self.draft = await asyncio.to_thread(
                self.service.adopt_draft, self.actor, self.site_id, resume_draft_id, self.session_id
            )
            lookup = await asyncio.to_thread(
                self.service.lookup_order, self.actor, self.site_id, self.draft["po"]
            )
            self.order = lookup.get("order")
            self._trace("draft_resumed", draft_id=resume_draft_id, revision=self.draft["revision"])

    def resume_note(self) -> str | None:
        if not self.draft:
            return None
        d = self.draft
        return (
            f"The connection dropped and was restored. Open draft for {d['po']}: delivered={d['delivered']}, "
            f"damaged={d['damaged']}, revision {d['revision']}. No receipt is posted yet. Read the totals back again "
            "(prepare_readback) before posting."
        )

    async def close(self, status: str = "ended", error: str | None = None) -> None:
        if self.closed:
            return
        self.closed = True
        self._flush_user()
        self._flush_model()
        self._trace("session_ended", status=status, error=error)
        await self.trace_writer.close()
        await asyncio.to_thread(
            self.recorder.update_session,
            self.site_id,
            self.session_id,
            {"status": status, "error": error, "ended_at": firestore.SERVER_TIMESTAMP},
        )

    # ------------------------------------------------------------------ output helpers
    def elapsed_ms(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000, 1)

    def _trace(self, kind: str, **data: Any) -> dict:
        self.seq += 1
        event = {"seq": self.seq, "t_ms": self.elapsed_ms(), "kind": kind, **jsonable(data)}
        self.trace_writer.put(self.seq, event)
        asyncio.ensure_future(self._safe_emit({"type": "trace", "event": event}))
        return event

    async def _safe_emit(self, message: dict) -> None:
        try:
            await self._emit(message)
        except Exception:  # noqa: BLE001 - the client may already be gone
            log.debug("emit failed", exc_info=True)

    def phase(self) -> str:
        if self.receipt:
            return "posted"
        if self.draft and self.draft["status"] == "needs_review":
            return "needs_review"
        rb = self.readback
        if rb and rb["status"] in {"awaiting_audio", "playing"}:
            return "reading_back"
        if self.turn_open:
            return "speaking"
        if rb and rb["status"] == "completed":
            return "awaiting_confirmation"
        return "listening"

    def snapshot(self) -> dict:
        rb = self.readback
        return jsonable(
            {
                "type": "state",
                "session_id": self.session_id,
                "mode": self.mode,
                "phase": self.phase(),
                "turn": self.turn,
                "order": self.order,
                "draft": self.draft,
                "readback": {k: rb[k] for k in ("ref", "revision", "status", "turn", "totals")}
                if rb
                else None,
                "receipt": self.receipt,
                "usage": self.usage,
            }
        )

    async def emit_state(self) -> None:
        await self._safe_emit(self.snapshot())

    def model_audible(self) -> bool:
        """True while the assistant is generating or the client has not finished playing the last turn."""
        if self.turn_open:
            return True
        last = self.turn
        return (
            last > 0
            and self.turn_audio.get(last, 0) > 0
            and last not in self.played_turns
            and last not in self.interrupted_turns
        )

    # ------------------------------------------------------------------ provider events
    async def on_model_audio(self, pcm24k: bytes) -> None:
        if not self.turn_open:
            self._flush_user()
            self.turn += 1
            self.turn_open = True
            await self._safe_emit({"type": "turn_start", "turn": self.turn, "t_ms": self.elapsed_ms()})
        self.turn_audio[self.turn] = self.turn_audio.get(self.turn, 0) + 1
        rb = self.readback
        if rb and rb["status"] == "awaiting_audio":
            rb["status"] = "playing"
            rb["turn"] = self.turn
            # Persist in the background so the first read-back sample is not delayed by a database write.
            rb["persist"] = asyncio.ensure_future(
                asyncio.to_thread(
                    self.service.transition_readback,
                    self.site_id,
                    rb["ref"],
                    "playing",
                    {"pending_playback"},
                    turn=self.turn,
                )
            )
            self._trace("readback_playing", ref=rb["ref"], revision=rb["revision"], turn=self.turn)
            asyncio.ensure_future(self.emit_state())
        await self._emit_audio(self.turn, pcm24k)

    async def on_model_turn_complete(self) -> None:
        if not self.turn_open:
            return
        self.turn_open = False
        self.completed_turns.add(self.turn)
        self._flush_model()
        await self._safe_emit(
            {"type": "turn_complete", "turn": self.turn, "audio_chunks": self.turn_audio.get(self.turn, 0)}
        )
        await self.emit_state()

    async def on_model_interrupted(self, source: str = "provider") -> None:
        turn = self.turn
        was_audible = self.model_audible()
        self.turn_open = False
        self.interrupted_turns.add(turn)
        self._flush_model(interrupted=True)
        self._trace("interruption", turn=turn, source=source, was_audible=was_audible)
        await self._safe_emit({"type": "interrupted", "turn": turn, "source": source})
        await self._invalidate_readback_for_turn(turn, reason=f"interrupted ({source})")
        await self.emit_state()

    async def _invalidate_readback_for_turn(self, turn: int, reason: str) -> None:
        rb = self.readback
        if not rb or rb["status"] not in {"awaiting_audio", "playing"}:
            return
        if rb["status"] == "playing" and rb["turn"] != turn:
            return
        rb["status"] = "interrupted"
        if rb.get("persist") is not None:
            await rb["persist"]
        await asyncio.to_thread(
            self.service.transition_readback,
            self.site_id,
            rb["ref"],
            "interrupted",
            {"pending_playback", "playing"},
            interrupted_reason=reason,
        )
        self._trace("readback_invalidated", ref=rb["ref"], revision=rb["revision"], reason=reason)

    async def on_user_text(self, text: str, source: str) -> None:
        text = text.strip()
        if not text:
            return
        self.utterances.append((time.perf_counter(), text, source))
        self._utterance_event.set()
        self._user_buffer.append(text)
        await self._safe_emit({"type": "transcript", "role": "user", "text": text, "source": source})

    async def on_model_transcript(self, text: str) -> None:
        if not text:
            return
        self._model_buffer.append(text)
        await self._safe_emit({"type": "transcript", "role": "model", "text": text})

    def _flush_user(self) -> None:
        if self._user_buffer:
            self._trace("user_utterance", text=" ".join(self._user_buffer).strip())
            self._user_buffer = []

    def _flush_model(self, interrupted: bool = False) -> None:
        if self._model_buffer:
            self._trace(
                "model_utterance",
                text="".join(self._model_buffer).strip(),
                interrupted=interrupted,
                turn=self.turn,
            )
            self._model_buffer = []

    async def on_tool_cancel(self, ids: list[str]) -> None:
        self._trace("tool_cancelled", ids=ids)

    async def on_usage(self, usage: dict[str, dict[str, int]]) -> None:
        for direction, buckets in usage.items():
            for modality, tokens in buckets.items():
                self.usage[direction][modality] = self.usage[direction].get(modality, 0) + tokens
        await asyncio.to_thread(self.recorder.add_usage, self.site_id, self.session_id, usage)
        await self._safe_emit({"type": "usage", "usage": self.usage})

    # ------------------------------------------------------------------ client events
    async def on_client_playback_done(self, turn: int) -> None:
        self.played_turns.add(turn)
        rb = self.readback
        if (
            rb
            and rb["status"] == "playing"
            and rb["turn"] == turn
            and turn in self.completed_turns
            and turn not in self.interrupted_turns
        ):
            if rb.get("persist") is not None:
                await rb["persist"]
            completed = await asyncio.to_thread(
                self.service.transition_readback,
                self.site_id,
                rb["ref"],
                "completed",
                {"playing"},
                completed_at=utcnow(),
            )
            if completed and completed["status"] == "completed":
                rb["status"] = "completed"
                rb["completed_mono"] = time.perf_counter()
                rb["utterance_mark"] = len(self.utterances)
                self._trace("readback_completed", ref=rb["ref"], revision=rb["revision"], turn=turn)
        await self.emit_state()

    async def on_client_playback_stopped(self, turn: int, reason: str) -> None:
        if turn in self.played_turns:
            return
        self.interrupted_turns.add(turn)
        self._trace("playback_stopped", turn=turn, reason=reason)
        await self._invalidate_readback_for_turn(turn, reason=f"playback stopped ({reason})")
        await self.emit_state()

    async def on_client_metric(self, kind: str, value_ms: float, outcome: str = "ok", **details: Any) -> None:
        metric = {
            "session_id": self.session_id,
            "mode": self.mode,
            "kind": kind,
            "value_ms": round(float(value_ms), 1),
            "outcome": outcome,
            "receiver_uid": self.actor.uid,
            **jsonable(details),
        }
        await asyncio.to_thread(self.recorder.add_metric, self.site_id, metric)
        self._trace("metric", metric=kind, value_ms=metric["value_ms"], outcome=outcome)

    async def on_client_confirm_tap(self, ref: str) -> dict:
        """Accessible confirmation: tapping Confirm after a completed read-back counts as consent."""
        async with self.lock:
            try:
                rb = self.readback
                if not rb or rb["ref"] != ref:
                    raise DomainError("readback_superseded", "That confirmation is no longer current")
                await asyncio.to_thread(
                    self.service.record_consent,
                    self.actor,
                    self.site_id,
                    ref,
                    self.session_id,
                    "tap",
                    "[tapped Confirm]",
                )
                self._trace("consent", ref=ref, source="tap")
                result = await self._post(ref)
            except DomainError as exc:
                result = exc.as_dict()
                self._trace("post_rejected", ref=ref, code=exc.code)
        await self.emit_state()
        return result

    # ------------------------------------------------------------------ tools
    async def handle_tool_call(self, call_id: str, name: str, args: dict) -> dict:
        started = time.perf_counter()
        self._flush_user()
        self._trace("tool_call", id=call_id, name=name, args=args)
        try:
            arg_model = ARG_MODELS.get(name)
            if arg_model is None:
                result: dict = {"ok": False, "code": "unknown_tool", "message": f"No tool named {name}"}
            else:
                parsed = arg_model.model_validate(args)
                async with self.lock:
                    result = await getattr(self, f"_tool_{name}")(parsed)
        except ValidationError as exc:
            first = exc.errors()[0]
            result = {
                "ok": False,
                "code": "invalid_arguments",
                "message": f"{'.'.join(map(str, first['loc']))}: {first['msg']}",
            }
        except DomainError as exc:
            result = exc.as_dict()
        except Exception:  # noqa: BLE001 - report a stable code to the model, keep details in logs
            log.exception("tool %s failed", name)
            result = {
                "ok": False,
                "code": "server_error",
                "message": "Temporary server problem. Call get_receipt before trying to post again.",
            }
        elapsed = (time.perf_counter() - started) * 1000
        result = jsonable(result)
        self._trace(
            "tool_result",
            id=call_id,
            name=name,
            ok=bool(result.get("ok")),
            code=result.get("code"),
            ms=round(elapsed, 1),
            result=_brief(result),
        )
        asyncio.ensure_future(self._record_server_metric("tool_latency", elapsed, tool=name))
        await self.emit_state()
        return result

    async def _record_server_metric(self, kind: str, value_ms: float, **details: Any) -> None:
        try:
            await asyncio.to_thread(
                self.recorder.add_metric,
                self.site_id,
                {
                    "session_id": self.session_id,
                    "mode": self.mode,
                    "kind": kind,
                    "value_ms": round(value_ms, 1),
                    "outcome": "ok",
                    **details,
                },
            )
        except Exception:  # noqa: BLE001
            log.debug("metric write failed", exc_info=True)

    async def _resolve_order(self, po: str | None) -> dict:
        digits = domain.extract_po_digits(po) if po else None
        if not digits and po:
            digits = "".join(ch for ch in po if ch.isdigit()) or None
        if self.order and (digits is None or self.order["po"].endswith(digits)):
            return self.order
        if not digits:
            raise DomainError("order_unknown", "Identify the order first with lookup_order")
        found = await asyncio.to_thread(self.service.lookup_order, self.actor, self.site_id, digits)
        if found["status"] not in {"found", "already_received"}:
            raise DomainError("order_unknown", "Identify the order first with lookup_order", lookup=found)
        self.order = found["order"]
        return self.order

    async def _tool_lookup_order(self, args: Any) -> dict:
        found = await asyncio.to_thread(
            self.service.lookup_order, self.actor, self.site_id, args.po, args.item
        )
        if found["status"] in {"found", "already_received"}:
            self.order = found["order"]
            if self.draft and self.draft["po"] != self.order["po"]:
                self.draft = None
                self.readback = None
        if found["status"] == "found":
            found["draft_revision"] = self.draft["revision"] if self.draft else 0
            found["next"] = (
                "Say the PO and expected quantity, then ask how many arrived and how many are damaged."
            )
        elif found["status"] == "already_received":
            found["next"] = "Tell the worker this order already has a receipt; call get_receipt for details."
        return found

    async def _tool_set_draft_counts(self, args: Any) -> dict:
        order = await self._resolve_order(args.po)
        if order["status"] != "open":
            raise DomainError(
                "receipt_already_posted",
                f"{order['po']} is already posted as {order.get('receipt_id')}. A quantity change now needs a supervisor adjustment.",
                receipt_id=order.get("receipt_id"),
                next_step="request_supervisor_adjustment",
            )
        if not self.draft or self.draft["po"] != order["po"]:
            self.draft = await asyncio.to_thread(
                self.service.open_draft, self.actor, self.site_id, order["po"], self.session_id
            )
        patch: dict[str, Any] = {}
        if args.delivered is not None:
            patch["delivered"] = args.delivered
        if args.damaged is not None:
            patch["damaged"] = args.damaged
        if not patch and not args.unit:
            raise DomainError("empty_patch", "Send at least one stated field")
        before = self.draft["revision"]
        view = await asyncio.to_thread(
            self.service.set_draft_counts,
            self.actor,
            self.site_id,
            self.draft["draft_id"],
            self.session_id,
            args.expected_revision,
            unit=args.unit,
            unit_confirmed_by_worker=args.unit_confirmed_by_worker,
            **patch,
        )
        self.draft = view
        if view["revision"] != before:
            if self.readback and self.readback["status"] in {"awaiting_audio", "playing", "completed"}:
                self._trace(
                    "readback_invalidated",
                    ref=self.readback["ref"],
                    revision=self.readback["revision"],
                    reason=f"revision {view['revision']}",
                )
            self.readback = None
            self._trace(
                "draft_revision",
                revision=view["revision"],
                delivered=view["delivered"],
                damaged=view["damaged"],
                totals=view["totals"],
            )
        if view["status"] == "needs_review":
            nxt = (
                "Tell the worker a supervisor must review this before posting ("
                + ", ".join(view["review_reasons"])
                + "). Do not post."
            )
        elif view["missing_fields"]:
            nxt = "Ask the worker for: " + ", ".join(view["missing_fields"])
        else:
            nxt = "Call prepare_readback now."
        return {"ok": True, "draft": _draft_brief(view), "next": nxt}

    async def _tool_prepare_readback(self, args: Any) -> dict:
        if args.po:
            await self._resolve_order(args.po)
        if not self.draft:
            raise DomainError("no_draft", "Record counts with set_draft_counts first")
        res = await asyncio.to_thread(
            self.service.prepare_readback, self.actor, self.site_id, self.draft["draft_id"], self.session_id
        )
        say = res["say"]["english" if self.language == "english" else "hinglish"]
        self.readback = {
            "ref": res["confirmation_ref"],
            "revision": res["revision"],
            "totals": res["totals"],
            "status": "awaiting_audio",
            "turn": None,
            "say": say,
            "completed_mono": None,
            "utterance_mark": None,
        }
        self.draft["active_readback"] = res["confirmation_ref"]
        self._trace(
            "readback_prepared", ref=res["confirmation_ref"], revision=res["revision"], totals=res["totals"]
        )
        return {
            "ok": True,
            "confirmation_ref": res["confirmation_ref"],
            "revision": res["revision"],
            "totals": res["totals"],
            "unit": res["unit"],
            "say": say,
            "next": "Speak 'say' now with these exact numbers, then wait for the worker to confirm or correct.",
        }

    def _utterances_after(self, rb: dict) -> list[tuple[float, str, str]]:
        """User turns recorded after the read-back finished, minus likely echo of the read-back itself."""
        return [
            (m, t, s)
            for (m, t, s) in self.utterances[rb["utterance_mark"] :]
            if s != "speech" or m > rb["completed_mono"] + ECHO_GUARD_S
        ]

    async def _consent_text_since(self, rb: dict) -> str:
        deadline = time.perf_counter() + self.settings.consent_wait_ms / 1000
        while True:
            texts = [t for (_m, t, _s) in self._utterances_after(rb)]
            if texts:
                return " ".join(texts)
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return ""
            self._utterance_event.clear()
            try:
                await asyncio.wait_for(self._utterance_event.wait(), remaining)
            except TimeoutError:
                pass

    async def _tool_post_receipt(self, args: Any) -> dict:
        ref = args.confirmation_ref.strip()
        rb_doc = await asyncio.to_thread(self.service.get_readback, self.site_id, ref)
        if not rb_doc or rb_doc.get("session_id") != self.session_id:
            raise DomainError(
                "readback_not_found", "Unknown confirmation reference for this session; call prepare_readback"
            )
        existing = await self._existing_post(ref)
        if existing is not None:
            return existing
        self.service._readback_usable(rb_doc)
        rb = self.readback
        if not rb or rb["ref"] != ref or rb.get("completed_mono") is None:
            raise DomainError(
                "readback_superseded", "That read-back is not the current one; call prepare_readback"
            )
        heard = await self._consent_text_since(rb)
        numbers = set(rb["totals"].values())
        verdict = domain.classify_consent(heard, numbers) if heard else "silence"
        self._trace("consent_check", ref=ref, heard=heard, verdict=verdict)
        if verdict != "affirm":
            code = "no_affirmative_turn" if verdict == "silence" else "consent_not_detected"
            raise DomainError(
                code,
                "The worker has not clearly confirmed this read-back. Ask them to say haan/yes, or what to change.",
                heard=heard,
            )
        source = (
            "typed_text"
            if all(s == "text" for (_m, _t, s) in self._utterances_after(rb))
            else "voice_transcript"
        )
        await asyncio.to_thread(
            self.service.record_consent, self.actor, self.site_id, ref, self.session_id, source, heard
        )
        self._trace("consent", ref=ref, source=source)
        return await self._post(ref)

    async def _existing_post(self, ref: str) -> dict | None:
        """A repeated post for an already-consumed read-back replays the stored operation result."""
        rb_doc = await asyncio.to_thread(self.service.get_readback, self.site_id, ref)
        if rb_doc and rb_doc["status"] == "consumed":
            return await asyncio.to_thread(
                self.service.post_receipt,
                self.actor,
                self.site_id,
                ref,
                self._operation_id(ref),
                self.session_id,
            )
        return None

    def _operation_id(self, ref: str) -> str:
        return f"OP-{self.session_id}-{ref}"

    async def _post(self, ref: str) -> dict:
        started = time.perf_counter()
        for attempt in range(POST_RETRIES):
            try:
                result = await asyncio.to_thread(
                    self.service.post_receipt,
                    self.actor,
                    self.site_id,
                    ref,
                    self._operation_id(ref),
                    self.session_id,
                )
                break
            except DomainError as exc:
                if exc.code != "ledger_busy" or attempt == POST_RETRIES - 1:
                    raise
                self._trace("post_retry", ref=ref, attempt=attempt + 1, code=exc.code)
                await asyncio.sleep(random.uniform(0.05, 0.3))
        commit_ms = (time.perf_counter() - started) * 1000
        receipt_id = result["receipt_id"]
        if receipt_id not in self.receipts:
            self.receipts.append(receipt_id)
            await asyncio.to_thread(
                self.recorder.update_session,
                self.site_id,
                self.session_id,
                {"receipts": firestore.ArrayUnion([receipt_id])},
            )
        self.receipt = result
        if self.readback and self.readback["ref"] == ref:
            self.readback["status"] = "consumed"
        if self.draft:
            self.draft["status"] = "posted"
            self.draft["receipt_id"] = receipt_id
        if self.order:
            self.order = {**self.order, "status": "received", "receipt_id": receipt_id}
        self._trace(
            "receipt_posted",
            receipt_id=receipt_id,
            case_id=result.get("case_id"),
            totals=result["totals"],
            replay=bool(result.get("idempotent_replay")),
            commit_ms=round(commit_ms, 1),
        )
        asyncio.ensure_future(self._record_server_metric("commit_time", commit_ms))
        await self._safe_emit({"type": "receipt_posted", **result, "commit_ms": round(commit_ms, 1)})
        spelled = " ".join(receipt_id.replace("-", " "))
        result = {
            **result,
            "say_receipt_id": spelled,
            "next": "Tell the worker the receipt ID and that a supervisor will review the difference."
            if result.get("case_id")
            else "Tell the worker the receipt ID.",
        }
        return result

    async def _tool_get_receipt(self, args: Any) -> dict:
        po = args.po
        if not po and not args.receipt_id and self.order:
            po = self.order["po"]
        elif po:
            po = (await self._resolve_order(po))["po"]
        res = await asyncio.to_thread(self.service.get_receipt, self.actor, self.site_id, args.receipt_id, po)
        if res.get("status") != "posted":
            return res
        r, case = res["receipt"], res.get("case")
        return {
            "ok": True,
            "status": "posted",
            "receipt_id": r["receipt_id"],
            "po": r["po"],
            "totals": {k: r[k] for k in ("expected", "delivered", "damaged", "available", "held", "missing")},
            "case_id": r.get("case_id"),
            "case_status": case["status"] if case else None,
            "stock": res.get("stock"),
        }

    async def _tool_request_supervisor_adjustment(self, args: Any) -> dict:
        return await asyncio.to_thread(
            self.service.request_adjustment,
            self.actor,
            self.site_id,
            args.receipt_id,
            args.delivered,
            args.damaged,
            args.note,
        )


def _draft_brief(view: dict) -> dict:
    return {
        k: view[k]
        for k in (
            "po",
            "unit",
            "expected",
            "delivered",
            "damaged",
            "revision",
            "status",
            "totals",
            "missing_fields",
            "review_reasons",
        )
    }


def _brief(result: dict) -> dict:
    keep = (
        "status",
        "code",
        "message",
        "confirmation_ref",
        "revision",
        "receipt_id",
        "case_id",
        "totals",
        "draft",
        "idempotent_replay",
        "heard",
    )
    return {k: result[k] for k in keep if k in result}
