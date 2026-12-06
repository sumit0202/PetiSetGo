"""PetiSetGo API and voice WebSocket."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import struct
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from google.cloud import firestore
from pydantic import BaseModel, Field

from . import seed
from .auth import identify
from .config import Settings, get_settings
from .errors import DomainError
from .gemini_live import GeminiLiveTransport
from .identity import Actor
from .pricing import load_rates
from .receiving import ReceivingService
from .recorder import METRIC_KINDS, Recorder
from .scripted import ScriptedTransport
from .session import VoiceSession
from .store import jsonable, make_client, short_code
from .tools import LANGUAGES, system_instruction

log = logging.getLogger("petisetgo")

_SECRET_PATTERN = re.compile(
    r"(?i)(authorization|bearer|access_token|refresh_token|api[_-]?key|x-goog-iap-jwt-assertion|private_key)([\"':=\s]+)([^\s\"',}]+)"
)


class RedactSecrets(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _SECRET_PATTERN.sub(lambda m: f"{m.group(1)}{m.group(2)}***", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactSecrets())


# --------------------------------------------------------------------------- request bodies
class CommitBody(BaseModel):
    confirmation_ref: str
    operation_id: str = Field(min_length=8, max_length=120)


class NoteBody(BaseModel):
    note: str = ""


class HeldBody(BaseModel):
    action: str
    qty: int
    reason: str


class ResolveBody(BaseModel):
    resolution: str
    reason: str


class AdjustBody(BaseModel):
    delivered: int
    damaged: int
    reason: str


class ManualDraftBody(BaseModel):
    po: str
    session_id: str


class ManualCountsBody(BaseModel):
    expected_revision: int
    delivered: int | None = None
    damaged: int | None = None


class ManualConfirmBody(BaseModel):
    operation_id: str = Field(min_length=8, max_length=120)
    session_id: str


class MetricBody(BaseModel):
    session_id: str
    mode: str
    kind: str
    value_ms: float = Field(ge=0, le=3_600_000)
    outcome: str = "ok"
    details: dict[str, Any] = Field(default_factory=dict)


class PauseBody(BaseModel):
    paused: bool


def create_app(settings: Settings | None = None, db: firestore.Client | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.app_env == "hosted" and not settings.iap_audience and not settings.public_demo:
            raise RuntimeError("APP_ENV=hosted requires IAP_AUDIENCE (Identity-Aware Proxy audience)")
        client = db or make_client(settings)
        app.state.db = client
        app.state.service = ReceivingService(client, settings.readback_ttl_seconds)
        app.state.recorder = Recorder(client)
        app.state.rates = load_rates(settings.pricing_file)
        yield

    app = FastAPI(title="PetiSetGo", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings

    @app.exception_handler(DomainError)
    async def domain_error(_: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=jsonable(exc.as_dict()))

    def service(request: Request) -> ReceivingService:
        return request.app.state.service

    def recorder(request: Request) -> Recorder:
        return request.app.state.recorder

    def actor(request: Request) -> Actor:
        return identify(settings, request.app.state.service, request.headers, request.query_params)

    def site_actor(site_id: str, who: Actor = Depends(actor)) -> Actor:
        who.require_site(site_id)
        return who

    # ------------------------------------------------------------------ public
    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/api/config")
    def config(request: Request) -> dict:
        svc: ReceivingService = request.app.state.service
        return {
            "app_env": settings.app_env,
            "uses_emulator": settings.uses_emulator,
            "live": {
                "model": settings.gemini_live_model,
                "location": settings.google_cloud_location,
                "project": settings.google_cloud_project,
                "transcription": settings.live_transcription,
                "input_rate": 16000,
                "output_rate": 24000,
            },
            "languages": list(LANGUAGES),
            "public_demo": settings.public_demo,
            "local_users": svc.list_local_users()
            if (settings.app_env == "local" and settings.uses_emulator) or settings.public_demo
            else [],
            "usage_stop_usd": settings.usage_stop_usd,
            "rates": {k: request.app.state.rates.get(k) for k in ("retrieved", "source", "currency")},
            "metric_definitions": METRIC_KINDS,
        }

    # ------------------------------------------------------------------ identity + reads
    @app.get("/api/me")
    def me(who: Actor = Depends(actor)) -> dict:
        return who.public()

    @app.get("/api/sites/{site_id}/orders")
    def orders(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> list[dict]:
        return svc.list_orders(who, site_id)

    @app.get("/api/sites/{site_id}/stock")
    def stock(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> list:
        return jsonable(svc.list_stock(who, site_id))

    @app.get("/api/sites/{site_id}/counts")
    def counts(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> dict:
        return {"counts": svc.counts(site_id), "stock": jsonable(svc.list_stock(who, site_id))}

    @app.get("/api/sites/{site_id}/receipts")
    def receipts(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> list:
        return jsonable(svc.list_receipts(who, site_id))

    @app.get("/api/sites/{site_id}/receipts.csv", response_class=PlainTextResponse)
    def receipts_csv(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> PlainTextResponse:
        return PlainTextResponse(
            svc.export_receipts_csv(who, site_id),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{site_id}-receipts.csv"'},
        )

    @app.get("/api/sites/{site_id}/receipts/{receipt_id}")
    def receipt(
        site_id: str,
        receipt_id: str,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        return jsonable(svc.get_receipt(who, site_id, receipt_id=receipt_id))

    @app.get("/api/sites/{site_id}/orders/{po}/receipt")
    def receipt_for_order(
        site_id: str, po: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> dict:
        return jsonable(svc.get_receipt(who, site_id, po=po))

    @app.post("/api/sites/{site_id}/receipts/commit")
    def commit(
        site_id: str,
        body: CommitBody,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        """Replay-safe commit for a read-back that already holds recorded consent."""
        return jsonable(svc.post_receipt(who, site_id, body.confirmation_ref, body.operation_id))

    @app.get("/api/sites/{site_id}/movements")
    def movements(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> list:
        return jsonable(svc.list_movements(who, site_id))

    @app.get("/api/sites/{site_id}/drafts/latest")
    def latest_draft(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> dict:
        return {"draft": svc.latest_open_draft(who, site_id)}

    # ------------------------------------------------------------------ supervisor
    @app.get("/api/sites/{site_id}/cases")
    def cases(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> list:
        return jsonable(svc.list_cases(who, site_id))

    @app.post("/api/sites/{site_id}/cases/{case_id}/acknowledge")
    def acknowledge(
        site_id: str,
        case_id: str,
        body: NoteBody,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        return jsonable(svc.acknowledge_case(who, site_id, case_id, body.note))

    @app.post("/api/sites/{site_id}/cases/{case_id}/held")
    def held(
        site_id: str,
        case_id: str,
        body: HeldBody,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        return jsonable(svc.move_held(who, site_id, case_id, body.qty, body.action, body.reason))

    @app.post("/api/sites/{site_id}/cases/{case_id}/resolve")
    def resolve(
        site_id: str,
        case_id: str,
        body: ResolveBody,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        return jsonable(svc.resolve_case(who, site_id, case_id, body.resolution, body.reason))

    @app.post("/api/sites/{site_id}/receipts/{receipt_id}/adjust")
    def adjust(
        site_id: str,
        receipt_id: str,
        body: AdjustBody,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        return jsonable(
            svc.record_adjustment(who, site_id, receipt_id, body.delivered, body.damaged, body.reason)
        )

    @app.get("/api/sites/{site_id}/audit")
    def audit(
        site_id: str, who: Actor = Depends(site_actor), svc: ReceivingService = Depends(service)
    ) -> list:
        return jsonable(svc.list_audit(who, site_id))

    # ------------------------------------------------------------------ manual entry (timed comparison path)
    @app.post("/api/sites/{site_id}/manual/sessions")
    def manual_session(
        site_id: str, who: Actor = Depends(site_actor), rec: Recorder = Depends(recorder)
    ) -> dict:
        who.require_role("receiver")
        session_id = f"MAN-{short_code(6)}"
        rec.start_session(
            site_id, session_id, {"mode": "manual", "receiver_uid": who.uid, "model": "none", "receipts": []}
        )
        return {"session_id": session_id}

    @app.post("/api/sites/{site_id}/manual/drafts")
    def manual_draft(
        site_id: str,
        body: ManualDraftBody,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        if not body.session_id.startswith("MAN-"):
            raise DomainError("invalid_session", "Manual drafts need a manual session")
        return jsonable(svc.open_draft(who, site_id, body.po, body.session_id, channel="manual"))

    @app.post("/api/sites/{site_id}/manual/drafts/{draft_id}/counts")
    def manual_counts(
        site_id: str,
        draft_id: str,
        body: ManualCountsBody,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        patch = {k: v for k, v in (("delivered", body.delivered), ("damaged", body.damaged)) if v is not None}
        return jsonable(svc.set_draft_counts(who, site_id, draft_id, None, body.expected_revision, **patch))

    @app.post("/api/sites/{site_id}/manual/drafts/{draft_id}/readback")
    def manual_readback(
        site_id: str,
        draft_id: str,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        draft = svc.get_draft(who, site_id, draft_id)
        return jsonable(svc.prepare_readback(who, site_id, draft_id, draft["session_id"], channel="manual"))

    @app.post("/api/sites/{site_id}/readbacks/{ref}/confirm")
    def manual_confirm(
        site_id: str,
        ref: str,
        body: ManualConfirmBody,
        request: Request,
        who: Actor = Depends(site_actor),
        svc: ReceivingService = Depends(service),
    ) -> dict:
        rb = svc.get_readback(site_id, ref)
        if rb is None:
            raise DomainError("readback_not_found", "Unknown confirmation reference")
        if rb["channel"] != "manual":
            raise DomainError("wrong_channel", "Voice read-backs are confirmed inside the voice session")
        svc.record_consent(
            who, site_id, ref, body.session_id, "manual_review_tap", "[tapped Post on review screen]"
        )
        result = svc.post_receipt(who, site_id, ref, body.operation_id, body.session_id)
        request.app.state.recorder.update_session(
            site_id, body.session_id, {"receipts": firestore.ArrayUnion([result["receipt_id"]])}
        )
        return jsonable(result)

    # ------------------------------------------------------------------ evidence
    @app.get("/api/sites/{site_id}/sessions")
    def sessions(site_id: str, who: Actor = Depends(site_actor), rec: Recorder = Depends(recorder)) -> list:
        rows = rec.list_sessions(site_id)
        if who.role == "receiver":
            rows = [r for r in rows if r.get("receiver_uid") == who.uid]
        return jsonable(rows)

    @app.get("/api/sites/{site_id}/sessions/{session_id}/trace")
    def trace(
        site_id: str, session_id: str, who: Actor = Depends(site_actor), rec: Recorder = Depends(recorder)
    ) -> dict:
        session_doc = rec.get_session(site_id, session_id)
        if session_doc is None:
            raise DomainError("not_found", "Session not found")
        if who.role == "receiver" and session_doc.get("receiver_uid") != who.uid:
            raise DomainError("forbidden", "Another receiver's session")
        return jsonable({"session": session_doc, "events": rec.list_trace(site_id, session_id)})

    @app.post("/api/sites/{site_id}/metrics")
    def add_metric(
        site_id: str, body: MetricBody, who: Actor = Depends(site_actor), rec: Recorder = Depends(recorder)
    ) -> dict:
        if body.kind not in METRIC_KINDS or body.mode not in {"live", "scripted", "manual"}:
            raise DomainError("invalid_metric", "Unknown metric kind or mode")
        rec.add_metric(
            site_id,
            {
                "session_id": body.session_id,
                "mode": body.mode,
                "kind": body.kind,
                "value_ms": round(body.value_ms, 1),
                "outcome": body.outcome,
                "receiver_uid": who.uid,
                **jsonable(body.details),
            },
        )
        return {"ok": True}

    @app.get("/api/sites/{site_id}/metrics/summary")
    def metrics_summary(
        site_id: str, who: Actor = Depends(site_actor), rec: Recorder = Depends(recorder)
    ) -> dict:
        return rec.metrics_summary(site_id)

    @app.get("/api/sites/{site_id}/metrics.csv", response_class=PlainTextResponse)
    def metrics_csv(
        site_id: str, who: Actor = Depends(site_actor), rec: Recorder = Depends(recorder)
    ) -> PlainTextResponse:
        rows = rec.list_metrics(site_id)
        cols = [
            "recorded_at",
            "mode",
            "kind",
            "value_ms",
            "outcome",
            "session_id",
            "speaker",
            "trial_id",
            "condition",
            "method",
        ]
        lines = [",".join(cols)]
        for m in sorted(rows, key=lambda r: str(r.get("recorded_at"))):
            speaker = hashlib.sha256(str(m.get("receiver_uid", "")).encode()).hexdigest()[:8]
            values = [
                str(jsonable(m.get("recorded_at", ""))),
                m.get("mode", ""),
                m.get("kind", ""),
                str(m.get("value_ms", "")),
                m.get("outcome", ""),
                m.get("session_id", ""),
                speaker,
                str(m.get("trial_id", "")),
                str(m.get("condition", "")),
                str(m.get("method", "")),
            ]
            lines.append(",".join(v.replace(",", ";") for v in values))
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/csv")

    @app.get("/api/usage/summary")
    def usage_summary(
        request: Request,
        site: str | None = None,
        hosting_usd_month: float | None = None,
        who: Actor = Depends(actor),
    ) -> dict:
        if site:
            who.require_site(site)
        rec: Recorder = request.app.state.recorder
        summary = rec.cost_summary(site, request.app.state.rates, hosting_usd_month)
        paused = request.app.state.db.collection("config").document("usage").get()
        summary["live_paused"] = bool(paused.exists and paused.to_dict().get("live_paused"))
        summary["usage_stop_usd"] = settings.usage_stop_usd
        summary["note"] = (
            "App-level stop: new live sessions are refused when the estimate reaches the ceiling or a supervisor pauses "
            "them. It does not cap Google Cloud billing; budget alerts only notify."
        )
        return summary

    @app.post("/api/usage/pause")
    def usage_pause(request: Request, body: PauseBody, who: Actor = Depends(actor)) -> dict:
        who.require_role("supervisor")
        request.app.state.db.collection("config").document("usage").set(
            {"live_paused": body.paused, "by": who.uid}, merge=True
        )
        return {"ok": True, "live_paused": body.paused}

    @app.post("/api/admin/reset")
    def admin_reset(request: Request, who: Actor = Depends(actor)) -> dict:
        who.require_role("supervisor")
        if not settings.uses_emulator:
            raise DomainError("forbidden", "Reset from the UI is limited to the Firestore emulator")
        db = request.app.state.db
        removed = seed.wipe_site(db, seed.DEMO_SITE)
        seed.seed_all(db)
        return {"ok": True, "removed": removed, "site": seed.DEMO_SITE}

    # ------------------------------------------------------------------ voice
    def origin_allowed(ws: WebSocket) -> bool:
        origin = ws.headers.get("origin")
        if origin is None:
            return settings.app_env == "local"
        host = ws.headers.get("host", "")
        return origin in settings.allowed_origins or origin in {f"https://{host}", f"http://{host}"}

    @app.websocket("/ws/voice")
    async def voice(ws: WebSocket) -> None:
        await ws.accept()
        send_lock = asyncio.Lock()

        async def emit(message: dict) -> None:
            async with send_lock:
                await ws.send_text(json.dumps(message))

        async def emit_audio(turn: int, pcm: bytes) -> None:
            async with send_lock:
                await ws.send_bytes(struct.pack("<I", turn) + pcm)

        svc: ReceivingService = ws.app.state.service
        rec: Recorder = ws.app.state.recorder
        q = ws.query_params
        site_id = q.get("site", seed.DEMO_SITE)
        mode = q.get("mode", "scripted")
        language = q.get("language", "hinglish")
        try:
            if not origin_allowed(ws):
                raise DomainError("forbidden", "Origin not allowed")
            who = await asyncio.to_thread(identify, settings, svc, ws.headers, q)
            who.require_site(site_id)
            who.require_role("receiver")
            if mode not in {"live", "scripted"}:
                raise DomainError("invalid_mode", "mode must be live or scripted")
            if language not in LANGUAGES:
                raise DomainError("invalid_language", f"language must be one of {list(LANGUAGES)}")
            if mode == "live":
                await asyncio.to_thread(_check_usage_stop, ws.app, settings)
        except DomainError as exc:
            await emit({"type": "error", **exc.as_dict(), "fatal": True})
            await ws.close(code=4403 if exc.http_status == 403 else 4401 if exc.http_status == 401 else 4409)
            return

        model_label = settings.gemini_live_model if mode == "live" else "scripted-rehearsal"
        session = VoiceSession(
            service=svc,
            recorder=rec,
            actor=who,
            site_id=site_id,
            mode=mode,
            language=language,
            settings=settings,
            emit=emit,
            emit_audio=emit_audio,
            model_label=model_label,
        )
        try:
            await session.start(resume_draft_id=q.get("resume_draft") or None)
        except DomainError as exc:
            await emit({"type": "error", **exc.as_dict(), "fatal": True})
            await session.close("failed", exc.code)
            await ws.close(code=4409)
            return

        if mode == "live":
            site_doc = (await asyncio.to_thread(svc.site_ref(site_id).get)).to_dict() or {}
            instruction = system_instruction(
                site_doc.get("name", site_id), who.display_name, language, session.resume_note()
            )
            transport: Any = GeminiLiveTransport(session, settings, instruction)
        else:
            transport = ScriptedTransport(session)
        session.transport = transport
        await emit(
            {
                "type": "session",
                "session_id": session.session_id,
                "mode": mode,
                "language": language,
                "transport": "gemini-live" if mode == "live" else "scripted-rehearsal",
                "model": model_label,
                "location": settings.google_cloud_location if mode == "live" else None,
                "input_rate": 16000,
                "output_rate": 24000,
                "draft": session.draft,
                "receiver": who.public(),
            }
        )

        transport_task = asyncio.create_task(transport.run())
        reader_task = asyncio.create_task(_read_client(ws, session, transport, emit))
        status, error = "ended", None
        try:
            done, _ = await asyncio.wait({transport_task, reader_task}, return_when=asyncio.FIRST_COMPLETED)
            if transport_task in done and transport_task.exception() is not None:
                exc = transport_task.exception()
                status, error = "failed", f"{type(exc).__name__}: {exc}"[:400]
                log.warning("live transport failed for %s: %s", session.session_id, error)
                await session.close(status, error)
                await session._safe_emit(
                    {
                        "type": "error",
                        "code": "provider_error",
                        "message": _friendly_provider_error(error),
                        "retryable": True,
                        "fatal": True,
                    }
                )
            elif reader_task in done and reader_task.exception() is not None:
                status, error = "failed", f"client: {reader_task.exception()}"[:400]
        finally:
            await transport.close()
            for task in (transport_task, reader_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(transport_task, reader_task, return_exceptions=True)
            await session.close(status, error)
            try:
                await ws.close()
            except RuntimeError:
                pass

    static_dir = settings.static_dir
    if static_dir and Path(static_dir).is_dir():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="web")

    return app


def _check_usage_stop(app: FastAPI, settings: Settings) -> None:
    paused = app.state.db.collection("config").document("usage").get()
    if paused.exists and paused.to_dict().get("live_paused"):
        raise DomainError("usage_stopped", "Live sessions are paused by a supervisor (usage stop control)")
    spend = app.state.recorder.estimated_spend(app.state.rates)
    if spend >= settings.usage_stop_usd:
        raise DomainError(
            "usage_stopped",
            f"Estimated live spend ${spend:.2f} reached the ${settings.usage_stop_usd:.2f} ceiling",
        )


def _friendly_provider_error(error: str) -> str:
    if "DefaultCredentialsError" in error or "credentials" in error.lower():
        return (
            "Live Gemini needs Google Cloud credentials on the server (Application Default Credentials or an attached "
            "service account). Use Scripted rehearsal, or configure credentials and reconnect."
        )
    if "PermissionDenied" in error or "403" in error:
        return "The Google Cloud project is not allowed to use the configured Live model. Check entitlement, model ID and region."
    if "NotFound" in error or "404" in error:
        return "The configured Live model or region was not found. Check GEMINI_LIVE_MODEL and GOOGLE_CLOUD_LOCATION."
    return "The live Gemini connection failed. Your draft is saved; press Reconnect."


async def _read_client(ws: WebSocket, session: VoiceSession, transport: Any, emit: Any) -> None:
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return
        if message.get("bytes") is not None:
            if len(message["bytes"]) <= 64_000:
                await transport.send_audio(message["bytes"])
            continue
        try:
            data = json.loads(message.get("text") or "{}")
        except json.JSONDecodeError:
            continue
        kind = data.get("type")
        if kind == "text" and isinstance(data.get("text"), str) and data["text"].strip():
            text = data["text"][:500]
            await transport.send_text(text)
            await session.on_user_text(text, "text")
        elif kind == "playback_done":
            await session.on_client_playback_done(int(data.get("turn", -1)))
        elif kind == "playback_stopped":
            await session.on_client_playback_stopped(
                int(data.get("turn", -1)), str(data.get("reason", "client"))[:40]
            )
        elif kind == "ptt_end":
            await transport.end_audio_stream()
        elif kind == "confirm_tap":
            result = await session.on_client_confirm_tap(str(data.get("ref", "")))
            if result.get("ok") and session.mode == "live":
                await transport.send_text(
                    f"(The receiver confirmed on screen. Receipt {result['receipt_id']} is posted. Tell them the receipt ID.)"
                )
        elif kind == "metric" and data.get("kind") in METRIC_KINDS:
            details = {
                k: v
                for k, v in (data.get("details") or {}).items()
                if isinstance(v, str | int | float | bool)
            }
            await session.on_client_metric(
                data["kind"], float(data.get("value_ms", 0)), str(data.get("outcome", "ok"))[:20], **details
            )
        elif kind == "ping":
            await emit({"type": "pong", "t": data.get("t")})
        elif kind == "stop":
            return


configure_logging()
app = create_app()
