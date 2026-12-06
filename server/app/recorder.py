"""Persisted evidence: sessions, ordered trace events, client latency metrics and model usage."""

from __future__ import annotations

import asyncio
import statistics
from typing import Any

from google.cloud import firestore

from .pricing import usage_cost
from .store import utcnow

METRIC_KINDS = {
    "reply_latency": "Client end of user speech -> first audible reply sample (playback scheduled start)",
    "interrupt_stop": "Client-detected user speech during playback -> playback stopped",
    "post_time": "Confirmation (end of affirmative turn or tap) -> receipt ID rendered on screen",
    "e2e_receiving": "Start pressed (or manual form opened) -> receipt ID rendered on screen",
    "tool_latency": "Server tool call received -> tool result ready",
    "commit_time": "Server post_receipt transaction start -> commit returned",
}


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("no values")
    k = (len(ordered) - 1) * pct
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def summarize(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "status": "not measured"}
    out: dict[str, Any] = {"n": len(values), "median_ms": round(statistics.median(values), 1)}
    out["p95_ms"] = round(percentile(values, 0.95), 1) if len(values) >= 20 else None
    out["p95_note"] = None if len(values) >= 20 else "p95 needs at least 20 samples"
    return out


class Recorder:
    def __init__(self, db: firestore.Client) -> None:
        self.db = db

    def _sessions(self, site_id: str) -> firestore.CollectionReference:
        return self.db.collection("sites").document(site_id).collection("sessions")

    def start_session(self, site_id: str, session_id: str, data: dict) -> None:
        self._sessions(site_id).document(session_id).set(
            {
                "session_id": session_id,
                "site_id": site_id,
                "status": "active",
                "started_at": utcnow(),
                "usage": {},
                **data,
            }
        )

    def update_session(self, site_id: str, session_id: str, data: dict) -> None:
        self._sessions(site_id).document(session_id).set({**data, "updated_at": utcnow()}, merge=True)

    def add_trace(self, site_id: str, session_id: str, seq: int, event: dict) -> None:
        self._sessions(site_id).document(session_id).collection("events").document(f"{seq:06d}").set(event)

    def get_session(self, site_id: str, session_id: str) -> dict | None:
        snap = self._sessions(site_id).document(session_id).get()
        return snap.to_dict() if snap.exists else None

    def list_trace(self, site_id: str, session_id: str) -> list[dict]:
        events = self._sessions(site_id).document(session_id).collection("events").order_by("seq").stream()
        return [e.to_dict() for e in events]

    def list_sessions(self, site_id: str, limit: int = 50) -> list[dict]:
        query = (
            self._sessions(site_id).order_by("started_at", direction=firestore.Query.DESCENDING).limit(limit)
        )
        return [s.to_dict() for s in query.stream()]

    def add_metric(self, site_id: str, metric: dict) -> None:
        self.db.collection("sites").document(site_id).collection("metrics").add(
            {**metric, "recorded_at": utcnow()}
        )

    def list_metrics(self, site_id: str) -> list[dict]:
        return [
            m.to_dict() for m in self.db.collection("sites").document(site_id).collection("metrics").stream()
        ]

    def metrics_summary(self, site_id: str) -> dict:
        metrics = self.list_metrics(site_id)
        out: dict[str, Any] = {"definitions": METRIC_KINDS, "by_mode": {}}
        for mode in ("live", "scripted", "manual"):
            rows = [m for m in metrics if m.get("mode") == mode]
            out["by_mode"][mode] = {
                kind: summarize(
                    [
                        float(m["value_ms"])
                        for m in rows
                        if m.get("kind") == kind and m.get("outcome", "ok") == "ok"
                    ]
                )
                for kind in METRIC_KINDS
            }
            out["by_mode"][mode]["failed_or_timed_out"] = sum(
                1 for m in rows if m.get("outcome") not in (None, "ok")
            )
        return out

    def add_usage(self, site_id: str, session_id: str, usage: dict) -> None:
        increments = {
            f"usage.{direction}.{modality}": firestore.Increment(tokens)
            for direction, buckets in usage.items()
            for modality, tokens in buckets.items()
            if tokens
        }
        if increments:
            self._sessions(site_id).document(session_id).update(increments)

    def cost_summary(self, site_id: str | None, rates: dict, hosting_usd_month: float | None = None) -> dict:
        """Model cost across all live sessions (including failed ones) divided by unique posted receipts."""
        query = self.db.collection_group("sessions")
        sessions = [s.to_dict() for s in query.stream()]
        if site_id:
            sessions = [s for s in sessions if s.get("site_id") == site_id]
        live = [s for s in sessions if s.get("mode") == "live"]
        total = 0.0
        unavailable: list[str] = []
        tokens = {"input": {}, "output": {}}
        receipts: set[str] = set()
        for s in live:
            usage = s.get("usage") or {}
            for direction in ("input", "output"):
                for modality, n in (usage.get(direction) or {}).items():
                    tokens[direction][modality] = tokens[direction].get(modality, 0) + n
            cost = usage_cost(usage, s.get("model", ""), rates)
            if cost["usd"] is None and cost["missing"]:
                unavailable.extend(cost["missing"])
            else:
                total += cost["usd"] or 0.0
            receipts.update(s.get("receipts", []))
        sessions_without_usage = sum(
            1
            for s in live
            if not (s.get("usage") or {}).get("input") and not (s.get("usage") or {}).get("output")
        )
        model_usd = None if unavailable else round(total, 6)
        return {
            "live_sessions": len(live),
            "failed_live_sessions": sum(1 for s in live if s.get("status") == "failed"),
            "sessions_without_usage": sessions_without_usage,
            "tokens": tokens,
            "model_usd_estimate": model_usd,
            "unavailable_reasons": sorted(set(unavailable)),
            "unique_posted_receipts": len(receipts),
            "model_usd_per_receipt": (
                round(model_usd / len(receipts), 6) if model_usd is not None and receipts else None
            ),
            "hosting_usd_month_input": hosting_usd_month,
            "rates_retrieved": rates.get("retrieved"),
            "rates_source": rates.get("source"),
            "is_estimate": True,
        }

    def estimated_spend(self, rates: dict) -> float:
        summary = self.cost_summary(None, rates)
        return summary["model_usd_estimate"] or 0.0


class TraceWriter:
    """Writes one session's trace events in order without blocking the audio loop."""

    def __init__(self, recorder: Recorder, site_id: str, session_id: str) -> None:
        self.recorder = recorder
        self.site_id = site_id
        self.session_id = session_id
        self.queue: asyncio.Queue[tuple[int, dict] | None] = asyncio.Queue()
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._run())

    def put(self, seq: int, event: dict) -> None:
        self.queue.put_nowait((seq, event))

    async def _run(self) -> None:
        while (item := await self.queue.get()) is not None:
            seq, event = item
            try:
                await asyncio.to_thread(self.recorder.add_trace, self.site_id, self.session_id, seq, event)
            except Exception:  # noqa: BLE001 - trace loss must not break the conversation
                pass

    async def close(self) -> None:
        if self.task is not None:
            self.queue.put_nowait(None)
            await self.task
