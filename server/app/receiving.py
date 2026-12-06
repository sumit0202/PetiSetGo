"""Receipt ledger: drafts, read-backs, the posting transaction and supervisor actions.

Every write that changes stock happens inside one Firestore transaction. The same code
runs against the emulator and against a hosted database.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import timedelta
from typing import Any

from google.api_core import exceptions as gexc
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from . import domain
from .errors import DomainError
from .identity import Actor
from .store import short_code, utcnow

UNSET: Any = object()
POST_TXN_ATTEMPTS = 20

READBACK_LIVE_STATES = {"pending_playback", "playing", "completed"}
RESOLUTIONS = {
    "reconciled_with_supplier",
    "credit_note_requested",
    "accepted_shortage",
    "returned_to_supplier",
    "other",
}


class ReceivingService:
    def __init__(self, db: firestore.Client, readback_ttl_seconds: int = 120) -> None:
        self.db = db
        self.readback_ttl = timedelta(seconds=readback_ttl_seconds)
        # Test-only fault injection points for the posting transaction.
        self.faults: set[str] = set()

    # ------------------------------------------------------------------ paths
    def site_ref(self, site_id: str) -> firestore.DocumentReference:
        return self.db.collection("sites").document(site_id)

    def col(self, site_id: str, name: str) -> firestore.CollectionReference:
        return self.site_ref(site_id).collection(name)

    def _audit(
        self, txn: firestore.Transaction | None, site_id: str, actor: Actor | None, action: str, **refs: Any
    ) -> None:
        doc = {
            "at": utcnow(),
            "actor": actor.uid if actor else "system",
            "role": actor.role if actor else "system",
            "action": action,
            **refs,
        }
        ref = self.col(site_id, "audit").document()
        if txn is None:
            ref.set(doc)
        else:
            txn.set(ref, doc)

    # ------------------------------------------------------------------ users
    def get_user(self, uid: str) -> Actor | None:
        snap = self.db.collection("users").document(uid).get()
        return Actor.from_doc(uid, snap.to_dict()) if snap.exists else None

    def find_user_by_email(self, email: str) -> Actor | None:
        query = self.db.collection("users").where(filter=FieldFilter("email", "==", email.lower())).limit(1)
        for snap in query.stream():
            return Actor.from_doc(snap.id, snap.to_dict())
        return None

    def list_local_users(self) -> list[dict]:
        query = self.db.collection("users").where(filter=FieldFilter("local_only", "==", True))
        return [Actor.from_doc(s.id, s.to_dict()).public() for s in query.stream()]

    # ------------------------------------------------------------------ orders
    @staticmethod
    def _order_view(doc: dict) -> dict:
        return {
            "po": doc["po"],
            "supplier": doc.get("supplier"),
            "sku": doc["sku"],
            "item_name": doc["item_name"],
            "item_name_hi": doc.get("item_name_hi", doc["item_name"]),
            "unit": doc["unit"],
            "expected_qty": doc["expected_qty"],
            "shipment_id": doc["shipment_id"],
            "status": doc["status"],
            "receipt_id": doc.get("receipt_id"),
        }

    def list_orders(self, actor: Actor, site_id: str) -> list[dict]:
        actor.require_site(site_id)
        return sorted(
            (self._order_view(s.to_dict()) for s in self.col(site_id, "orders").stream()),
            key=lambda o: o["po"],
        )

    def lookup_order(
        self, actor: Actor, site_id: str, po: str | None = None, item: str | None = None
    ) -> dict:
        """Resolve an order within the actor's site. Several matches means the worker must choose."""
        actor.require_site(site_id)
        orders = [s.to_dict() for s in self.col(site_id, "orders").stream()]
        digits = domain.extract_po_digits(po) if po else None
        if po and not digits:
            digits = "".join(ch for ch in po if ch.isdigit()) or None
        matches = orders
        if digits:
            matches = [o for o in matches if o.get("po_digits") == digits]
        if item:
            needle = item.strip().lower()
            matches = [
                o
                for o in matches
                if needle in o["item_name"].lower()
                or needle in o.get("item_name_hi", "").lower()
                or any(needle in a or a in needle for a in o.get("aliases", []))
            ]
        if not digits and not item:
            matches = []
        open_matches = [o for o in matches if o["status"] == "open"]
        if len(matches) > 1 and len(open_matches) == 1 and not digits:
            matches = open_matches
        views = [self._order_view(o) for o in matches]
        if not views:
            return {"ok": True, "status": "not_found", "matches": [], "query": {"po": po, "item": item}}
        if len(views) > 1:
            return {
                "ok": True,
                "status": "ambiguous",
                "matches": views,
                "ask": "Ask the worker which order: " + " or ".join(v["po"] for v in views),
            }
        order = views[0]
        status = "found" if order["status"] == "open" else "already_received"
        return {"ok": True, "status": status, "order": order, "matches": views}

    # ------------------------------------------------------------------ drafts
    @staticmethod
    def _draft_view(draft: dict) -> dict:
        delivered, damaged = draft.get("delivered"), draft.get("damaged")
        totals = None
        if delivered is not None and damaged is not None and damaged <= delivered:
            totals = domain.compute_totals(draft["expected"], delivered, damaged).as_dict()
        issues = [i.as_dict() for i in domain.validate_counts(draft["expected"], delivered, damaged)]
        return {
            "draft_id": draft["draft_id"],
            "po": draft["po"],
            "unit": draft["unit"],
            "expected": draft["expected"],
            "delivered": delivered,
            "damaged": damaged,
            "revision": draft["revision"],
            "status": draft["status"],
            "totals": totals,
            "missing_fields": domain.missing_fields(delivered, damaged),
            "issues": issues,
            "review_reasons": draft.get("review_reasons", []),
            "active_readback": draft.get("active_readback"),
            "receipt_id": draft.get("receipt_id"),
            "session_id": draft.get("session_id"),
            "history": draft.get("history", []),
        }

    def _check_draft_binding(self, actor: Actor, draft: dict, session_id: str | None) -> None:
        if draft["receiver_uid"] != actor.uid:
            raise DomainError("forbidden", "This draft belongs to another receiver")
        if session_id is not None and draft["session_id"] != session_id:
            raise DomainError(
                "draft_session_mismatch", "This draft is bound to a different session; reconnect to adopt it"
            )

    def open_draft(
        self, actor: Actor, site_id: str, po: str, session_id: str, channel: str = "voice"
    ) -> dict:
        actor.require_site(site_id)
        actor.require_role("receiver")
        draft_id = f"D-{session_id}-{po}"
        order_ref = self.col(site_id, "orders").document(po)
        draft_ref = self.col(site_id, "drafts").document(draft_id)

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            order_snap = order_ref.get(transaction=txn)
            if not order_snap.exists:
                raise DomainError("order_not_found", f"No order {po} at this site", po=po)
            order = order_snap.to_dict()
            if order["status"] == "received":
                raise DomainError(
                    "already_posted",
                    f"{po} already has receipt {order['receipt_id']}",
                    receipt_id=order["receipt_id"],
                    po=po,
                )
            if order["status"] != "open":
                raise DomainError("order_not_receivable", f"{po} is {order['status']}", po=po)
            draft_snap = draft_ref.get(transaction=txn)
            if draft_snap.exists:
                draft = draft_snap.to_dict()
                self._check_draft_binding(actor, draft, session_id)
                return draft
            now = utcnow()
            draft = {
                "draft_id": draft_id,
                "site_id": site_id,
                "po": po,
                "sku": order["sku"],
                "shipment_id": order["shipment_id"],
                "unit": order["unit"],
                "expected": order["expected_qty"],
                "delivered": None,
                "damaged": None,
                "revision": 0,
                "status": "open",
                "review_reasons": [],
                "receiver_uid": actor.uid,
                "session_id": session_id,
                "channel": channel,
                "active_readback": None,
                "history": [],
                "created_at": now,
                "updated_at": now,
            }
            txn.set(draft_ref, draft)
            self._audit(txn, site_id, actor, "draft_opened", draft_id=draft_id, po=po, session_id=session_id)
            return draft

        return self._draft_view(run(self.db.transaction()))

    def adopt_draft(self, actor: Actor, site_id: str, draft_id: str, session_id: str) -> dict:
        """Rebind an open draft to a new session after a reconnect. Any old read-back is superseded."""
        actor.require_site(site_id)
        actor.require_role("receiver")
        draft_ref = self.col(site_id, "drafts").document(draft_id)

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            snap = draft_ref.get(transaction=txn)
            if not snap.exists:
                raise DomainError("draft_not_found", "Draft not found", draft_id=draft_id)
            draft = snap.to_dict()
            self._check_draft_binding(actor, draft, None)
            rb_ref = None
            if draft.get("active_readback"):
                rb_ref = self.col(site_id, "readbacks").document(draft["active_readback"])
                rb_snap = rb_ref.get(transaction=txn)
            if rb_ref is not None and rb_snap.exists and rb_snap.to_dict()["status"] in READBACK_LIVE_STATES:
                txn.update(
                    rb_ref,
                    {"status": "superseded", "superseded_reason": "session_changed", "updated_at": utcnow()},
                )
            old_session = draft["session_id"]
            draft.update({"session_id": session_id, "active_readback": None, "updated_at": utcnow()})
            txn.update(
                draft_ref,
                {"session_id": session_id, "active_readback": None, "updated_at": draft["updated_at"]},
            )
            self._audit(
                txn,
                site_id,
                actor,
                "draft_adopted",
                draft_id=draft_id,
                old_session=old_session,
                session_id=session_id,
            )
            return draft

        return self._draft_view(run(self.db.transaction()))

    def get_draft(self, actor: Actor, site_id: str, draft_id: str) -> dict:
        actor.require_site(site_id)
        snap = self.col(site_id, "drafts").document(draft_id).get()
        if not snap.exists:
            raise DomainError("draft_not_found", "Draft not found", draft_id=draft_id)
        draft = snap.to_dict()
        if actor.role == "receiver" and draft["receiver_uid"] != actor.uid:
            raise DomainError("forbidden", "This draft belongs to another receiver")
        return self._draft_view(draft)

    def latest_open_draft(self, actor: Actor, site_id: str) -> dict | None:
        actor.require_site(site_id)
        query = self.col(site_id, "drafts").where(filter=FieldFilter("receiver_uid", "==", actor.uid))
        drafts = [s.to_dict() for s in query.stream()]
        drafts = [d for d in drafts if d["status"] in {"open", "needs_review"}]
        if not drafts:
            return None
        return self._draft_view(max(drafts, key=lambda d: d["updated_at"]))

    def set_draft_counts(
        self,
        actor: Actor,
        site_id: str,
        draft_id: str,
        session_id: str | None,
        expected_revision: int,
        delivered: Any = UNSET,
        damaged: Any = UNSET,
        unit: str | None = None,
        unit_confirmed_by_worker: bool = False,
    ) -> dict:
        """Apply an explicit field patch. A field that is not in the patch keeps its value."""
        actor.require_site(site_id)
        actor.require_role("receiver")
        draft_ref = self.col(site_id, "drafts").document(draft_id)

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            snap = draft_ref.get(transaction=txn)
            if not snap.exists:
                raise DomainError("draft_not_found", "Draft not found", draft_id=draft_id)
            draft = snap.to_dict()
            self._check_draft_binding(actor, draft, session_id)
            if draft["status"] == "posted":
                raise DomainError(
                    "receipt_already_posted",
                    "This delivery is already posted. A quantity change now needs a supervisor adjustment.",
                    receipt_id=draft.get("receipt_id"),
                    next_step="request_supervisor_adjustment",
                )
            if draft["status"] == "closed":
                raise DomainError("draft_closed", "This draft was closed by a supervisor; start a new count")
            if expected_revision != draft["revision"]:
                raise DomainError(
                    "revision_conflict",
                    "The draft changed since you last read it; use the current revision",
                    current=self._draft_view(draft),
                )
            rb_ref = (
                self.col(site_id, "readbacks").document(draft["active_readback"])
                if draft.get("active_readback")
                else None
            )
            rb_snap = rb_ref.get(transaction=txn) if rb_ref is not None else None

            review_reasons = [r for r in draft.get("review_reasons", []) if r != "over_delivery"]
            spoken_unit = domain.normalize_unit(unit)
            if spoken_unit and spoken_unit != draft["unit"]:
                if not unit_confirmed_by_worker:
                    raise DomainError(
                        "unit_mismatch",
                        f"The order is counted in {draft['unit']}s but the worker said {unit}. Ask which unit they mean.",
                        order_unit=draft["unit"],
                        spoken_unit=spoken_unit,
                        ask_hinglish=f"{draft['unit']} ya {unit}?",
                    )
                if "unit_mismatch" not in review_reasons:
                    review_reasons.append("unit_mismatch")

            new_delivered = draft["delivered"] if delivered is UNSET else delivered
            new_damaged = draft["damaged"] if damaged is UNSET else damaged
            issues = domain.validate_counts(draft["expected"], new_delivered, new_damaged)
            blocking = [i for i in issues if i.blocking]
            if blocking:
                raise DomainError(blocking[0].code, blocking[0].message, current=self._draft_view(draft))
            if any(i.code == "over_delivery" for i in issues):
                review_reasons.append("over_delivery")

            changed = [
                name
                for name, old, new in (
                    ("delivered", draft["delivered"], new_delivered),
                    ("damaged", draft["damaged"], new_damaged),
                )
                if old != new
            ]
            if not changed and review_reasons == draft.get("review_reasons", []):
                view = self._draft_view(draft)
                view["unchanged"] = True
                return view

            now = utcnow()
            revision = draft["revision"] + 1
            status = "needs_review" if review_reasons else "open"
            history = draft.get("history", []) + [
                {
                    "revision": revision,
                    "delivered": new_delivered,
                    "damaged": new_damaged,
                    "changed": changed,
                    "at": now.isoformat(),
                }
            ]
            update = {
                "delivered": new_delivered,
                "damaged": new_damaged,
                "revision": revision,
                "status": status,
                "review_reasons": review_reasons,
                "active_readback": None,
                "history": history,
                "updated_at": now,
            }
            if rb_snap is not None and rb_snap.exists and rb_snap.to_dict()["status"] in READBACK_LIVE_STATES:
                txn.update(
                    rb_ref,
                    {"status": "superseded", "superseded_reason": f"revision {revision}", "updated_at": now},
                )
            review_ref = self.col(site_id, "cases").document(f"REV-{draft_id}")
            if review_reasons:
                txn.set(
                    review_ref,
                    {
                        "case_id": f"REV-{draft_id}",
                        "kind": "pre_post_review",
                        "po": draft["po"],
                        "draft_id": draft_id,
                        "status": "open",
                        "reasons": [{"code": r} for r in review_reasons],
                        "delivered": new_delivered,
                        "damaged": new_damaged,
                        "expected": draft["expected"],
                        "unit": draft["unit"],
                        "spoken_unit": spoken_unit,
                        "receipt_id": None,
                        "held_remaining": 0,
                        "summary_en": f"{draft['po']}: needs supervisor review before posting ({', '.join(review_reasons)}).",
                        "summary_hi": f"{draft['po']}: post karne se pehle supervisor review zaroori ({', '.join(review_reasons)}).",
                        "history": [{"at": now.isoformat(), "by": actor.uid, "action": "opened"}],
                        "created_at": now,
                        "updated_at": now,
                    },
                    merge=True,
                )
            elif draft.get("review_reasons"):
                txn.set(review_ref, {"status": "withdrawn", "updated_at": now}, merge=True)
            txn.update(draft_ref, update)
            self._audit(
                txn,
                site_id,
                actor,
                "draft_revised",
                draft_id=draft_id,
                revision=revision,
                changed=changed,
                delivered=new_delivered,
                damaged=new_damaged,
                session_id=session_id,
            )
            draft.update(update)
            return self._draft_view(draft)

        return run(self.db.transaction())

    # ------------------------------------------------------------------ read-back
    def prepare_readback(
        self, actor: Actor, site_id: str, draft_id: str, session_id: str | None, channel: str = "voice"
    ) -> dict:
        """Issue a short-lived confirmation reference bound to receiver, site, session and revision."""
        actor.require_site(site_id)
        actor.require_role("receiver")
        draft_ref = self.col(site_id, "drafts").document(draft_id)

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            snap = draft_ref.get(transaction=txn)
            if not snap.exists:
                raise DomainError("draft_not_found", "Draft not found", draft_id=draft_id)
            draft = snap.to_dict()
            self._check_draft_binding(actor, draft, session_id)
            order_snap = self.col(site_id, "orders").document(draft["po"]).get(transaction=txn)
            order = order_snap.to_dict()
            old_rb_ref = (
                self.col(site_id, "readbacks").document(draft["active_readback"])
                if draft.get("active_readback")
                else None
            )
            old_rb = old_rb_ref.get(transaction=txn) if old_rb_ref is not None else None
            if draft["status"] == "posted" or order["status"] == "received":
                raise DomainError(
                    "already_posted", "This delivery is already posted", receipt_id=order.get("receipt_id")
                )
            if draft["status"] == "needs_review":
                raise DomainError(
                    "needs_supervisor_review",
                    "This count needs a supervisor before it can be posted",
                    review_reasons=draft.get("review_reasons", []),
                    case_id=f"REV-{draft_id}",
                )
            if draft["status"] != "open" or order["status"] != "open":
                raise DomainError("order_not_receivable", "This order cannot be received now")
            missing = domain.missing_fields(draft["delivered"], draft["damaged"])
            if missing:
                raise DomainError(
                    "incomplete_counts", "Ask the worker for: " + ", ".join(missing), missing_fields=missing
                )
            totals = domain.compute_totals(draft["expected"], draft["delivered"], draft["damaged"])
            now = utcnow()
            if old_rb is not None and old_rb.exists and old_rb.to_dict()["status"] in READBACK_LIVE_STATES:
                txn.update(
                    old_rb_ref,
                    {"status": "superseded", "superseded_reason": "new read-back", "updated_at": now},
                )
            ref = f"CF-{short_code(6)}"
            manual = channel == "manual"
            lines = domain.readback_lines(
                draft["po"],
                order["item_name"],
                order.get("item_name_hi", order["item_name"]),
                draft["unit"],
                totals,
            )
            doc = {
                "ref": ref,
                "site_id": site_id,
                "draft_id": draft_id,
                "po": draft["po"],
                "revision": draft["revision"],
                "receiver_uid": actor.uid,
                "session_id": session_id,
                "channel": channel,
                "totals": totals.as_dict(),
                "unit": draft["unit"],
                "status": "completed" if manual else "pending_playback",
                "turn": None,
                "created_at": now,
                "completed_at": now if manual else None,
                "expires_at": now + self.readback_ttl,
                "consent_at": None,
                "lines": lines,
            }
            txn.set(self.col(site_id, "readbacks").document(ref), doc)
            txn.update(draft_ref, {"active_readback": ref, "updated_at": now})
            self._audit(
                txn,
                site_id,
                actor,
                "readback_prepared",
                draft_id=draft_id,
                ref=ref,
                revision=draft["revision"],
                session_id=session_id,
            )
            return doc

        doc = run(self.db.transaction())
        return {
            "ok": True,
            "confirmation_ref": doc["ref"],
            "revision": doc["revision"],
            "po": doc["po"],
            "unit": doc["unit"],
            "totals": doc["totals"],
            "expires_in_seconds": int(self.readback_ttl.total_seconds()),
            "say": doc["lines"],
            "status": doc["status"],
        }

    def get_readback(self, site_id: str, ref: str) -> dict | None:
        snap = self.col(site_id, "readbacks").document(ref).get()
        return snap.to_dict() if snap.exists else None

    def transition_readback(
        self, site_id: str, ref: str, to: str, allowed_from: set[str], **fields: Any
    ) -> dict | None:
        """Move a read-back through its playback lifecycle; ignore stale transitions."""
        rb_ref = self.col(site_id, "readbacks").document(ref)

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict | None:
            snap = rb_ref.get(transaction=txn)
            if not snap.exists:
                return None
            rb = snap.to_dict()
            if rb["status"] not in allowed_from:
                return rb
            update = {"status": to, "updated_at": utcnow(), **fields}
            txn.update(rb_ref, update)
            rb.update(update)
            return rb

        return run(self.db.transaction())

    def record_consent(
        self, actor: Actor, site_id: str, ref: str, session_id: str | None, source: str, text: str
    ) -> dict:
        """Store evidence of an affirmative user turn that followed a completed read-back."""
        actor.require_site(site_id)
        rb_ref = self.col(site_id, "readbacks").document(ref)

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            snap = rb_ref.get(transaction=txn)
            if not snap.exists:
                raise DomainError("readback_not_found", "Unknown confirmation reference", ref=ref)
            rb = snap.to_dict()
            if rb["receiver_uid"] != actor.uid or (session_id is not None and rb["session_id"] != session_id):
                raise DomainError("forbidden", "This confirmation belongs to another receiver or session")
            self._readback_usable(rb)
            now = utcnow()
            update = {
                "consent_at": now,
                "consent_source": source,
                "consent_text": text[:200],
                "updated_at": now,
            }
            txn.update(rb_ref, update)
            rb.update(update)
            return rb

        return run(self.db.transaction())

    @staticmethod
    def _readback_usable(rb: dict) -> None:
        status = rb["status"]
        if status == "superseded":
            raise DomainError(
                "readback_superseded",
                "The counts changed after this read-back; read back again",
                ref=rb["ref"],
            )
        if status == "interrupted":
            raise DomainError(
                "readback_interrupted", "The read-back was interrupted; read the totals again", ref=rb["ref"]
            )
        if status in {"pending_playback", "playing"}:
            raise DomainError(
                "readback_not_completed", "The read-back has not finished playing", ref=rb["ref"]
            )
        if status == "consumed":
            raise DomainError("readback_consumed", "This read-back was already used to post", ref=rb["ref"])
        if status != "completed":
            raise DomainError("readback_invalid", f"Read-back is {status}", ref=rb["ref"])
        if utcnow() > rb["expires_at"]:
            raise DomainError(
                "readback_expired", "The confirmation expired; read the totals again", ref=rb["ref"]
            )

    # ------------------------------------------------------------------ posting
    @staticmethod
    def _payload_hash(site_id: str, rb: dict) -> str:
        payload = {
            "site": site_id,
            "ref": rb["ref"],
            "draft": rb["draft_id"],
            "revision": rb["revision"],
            "delivered": rb["totals"]["delivered"],
            "damaged": rb["totals"]["damaged"],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def post_receipt(
        self, actor: Actor, site_id: str, ref: str, operation_id: str, session_id: str | None = None
    ) -> dict:
        """Post one receipt, its stock movements and a linked case in a single transaction."""
        actor.require_site(site_id)
        actor.require_role("receiver")
        if not operation_id or len(operation_id) > 120:
            raise DomainError("invalid_operation_id", "A stable operation ID is required")
        rb_ref = self.col(site_id, "readbacks").document(ref)
        op_ref = self.col(site_id, "operations").document(operation_id)

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            op_snap = op_ref.get(transaction=txn)
            rb_snap = rb_ref.get(transaction=txn)
            if not rb_snap.exists:
                raise DomainError("readback_not_found", "Unknown confirmation reference", ref=ref)
            rb = rb_snap.to_dict()
            payload_hash = self._payload_hash(site_id, rb)
            if op_snap.exists:
                op = op_snap.to_dict()
                if op["payload_hash"] == payload_hash and op["actor"] == actor.uid:
                    return {**op["result"], "idempotent_replay": True}
                raise DomainError(
                    "operation_conflict", "This operation ID was already used for a different request"
                )

            draft_ref = self.col(site_id, "drafts").document(rb["draft_id"])
            draft = draft_ref.get(transaction=txn).to_dict()
            order_ref = self.col(site_id, "orders").document(draft["po"])
            order = order_ref.get(transaction=txn).to_dict()
            key_ref = self.col(site_id, "receipt_keys").document(order["shipment_id"])
            key_snap = key_ref.get(transaction=txn)
            stock_ref = self.col(site_id, "stock").document(order["sku"])
            stock_snap = stock_ref.get(transaction=txn)

            if key_snap.exists:
                existing = key_snap.to_dict()["receipt_id"]
                raise DomainError(
                    "already_posted", f"Shipment already posted as {existing}", receipt_id=existing
                )
            if rb["receiver_uid"] != actor.uid or rb["site_id"] != site_id:
                raise DomainError("forbidden", "This confirmation belongs to another receiver")
            if session_id is not None and rb["session_id"] is not None and rb["session_id"] != session_id:
                raise DomainError("forbidden", "This confirmation belongs to another session")
            self._readback_usable(rb)
            if not rb.get("consent_at"):
                raise DomainError("no_affirmative_turn", "The worker has not confirmed this read-back yet")
            if rb.get("completed_at") is None or rb["consent_at"] < rb["completed_at"]:
                raise DomainError("no_affirmative_turn", "Confirmation must follow the completed read-back")
            if draft["revision"] != rb["revision"] or draft.get("active_readback") != ref:
                raise DomainError(
                    "readback_superseded", "The counts changed after this read-back; read back again", ref=ref
                )
            if draft["status"] == "needs_review":
                raise DomainError(
                    "needs_supervisor_review", "A supervisor must review this count before posting"
                )
            if draft["status"] != "open" or order["status"] != "open":
                raise DomainError("order_not_receivable", f"{order['po']} is {order['status']}")

            totals = domain.compute_totals(order["expected_qty"], draft["delivered"], draft["damaged"])
            if totals.over:
                raise DomainError(
                    "needs_supervisor_review", "Over-delivery needs a supervisor before posting"
                )
            now = utcnow()
            receipt_id = f"R-{order['po_digits']}-{short_code(4)}"
            case_id = (
                f"CASE-{order['po_digits']}-{short_code(4)}" if (totals.missing or totals.damaged) else None
            )
            stock = (
                stock_snap.to_dict()
                if stock_snap.exists
                else {
                    "sku": order["sku"],
                    "unit": order["unit"],
                    "available": 0,
                    "held": 0,
                    "written_off": 0,
                    "version": 0,
                }
            )
            stock_after = {
                **stock,
                "available": stock["available"] + totals.available,
                "held": stock["held"] + totals.held,
                "version": stock.get("version", 0) + 1,
                "updated_at": now,
            }
            receipt = {
                "receipt_id": receipt_id,
                "site_id": site_id,
                "po": order["po"],
                "shipment_id": order["shipment_id"],
                "sku": order["sku"],
                "item_name": order["item_name"],
                "unit": order["unit"],
                "supplier": order.get("supplier"),
                **{k: v for k, v in totals.as_dict().items() if k != "over"},
                "receiver_uid": actor.uid,
                "session_id": rb["session_id"],
                "channel": rb["channel"],
                "operation_id": operation_id,
                "draft_id": rb["draft_id"],
                "revision": rb["revision"],
                "confirmation_ref": ref,
                "consent_source": rb.get("consent_source"),
                "consent_text": rb.get("consent_text"),
                "case_id": case_id,
                "status": "posted",
                "posted_at": now,
                "adjustments": [],
                "effective": {
                    "delivered": totals.delivered,
                    "damaged": totals.damaged,
                    "available": totals.available,
                    "held": totals.held,
                    "missing": totals.missing,
                },
            }
            txn.set(self.col(site_id, "receipts").document(receipt_id), receipt)
            txn.create(
                key_ref,
                {"receipt_id": receipt_id, "shipment_id": order["shipment_id"], "po": order["po"], "at": now},
            )
            txn.set(stock_ref, stock_after)
            for bucket, qty in (("available", totals.available), ("held", totals.held)):
                if qty:
                    txn.set(
                        self.col(site_id, "movements").document(f"M-{receipt_id}-{bucket[0].upper()}"),
                        {
                            "receipt_id": receipt_id,
                            "case_id": case_id,
                            "sku": order["sku"],
                            "unit": order["unit"],
                            "bucket": bucket,
                            "qty": qty,
                            "kind": "receipt",
                            "at": now,
                            "by": actor.uid,
                            "reason": "goods received",
                        },
                    )
            if case_id:
                reasons = []
                if totals.missing:
                    reasons.append(
                        {
                            "code": "shortage",
                            "qty": totals.missing,
                            "unit": order["unit"],
                            "action": "Reconcile with supplier",
                        }
                    )
                if totals.damaged:
                    reasons.append(
                        {
                            "code": "damage",
                            "qty": totals.damaged,
                            "unit": order["unit"],
                            "action": "Hold for inspection",
                        }
                    )
                txn.set(
                    self.col(site_id, "cases").document(case_id),
                    {
                        "case_id": case_id,
                        "kind": "receipt_discrepancy",
                        "receipt_id": receipt_id,
                        "po": order["po"],
                        "sku": order["sku"],
                        "item_name": order["item_name"],
                        "unit": order["unit"],
                        "supplier": order.get("supplier"),
                        "status": "open",
                        "reasons": reasons,
                        "held_remaining": totals.held,
                        "summary_en": _case_summary_en(order, totals),
                        "summary_hi": _case_summary_hi(order, totals),
                        "supplier_claim": "not_settled",
                        "adjustment_requests": [],
                        "history": [
                            {
                                "at": now.isoformat(),
                                "by": actor.uid,
                                "action": "opened_by_receipt",
                                "receipt_id": receipt_id,
                            }
                        ],
                        "created_at": now,
                        "updated_at": now,
                    },
                )
            txn.update(order_ref, {"status": "received", "receipt_id": receipt_id, "received_at": now})
            txn.update(draft_ref, {"status": "posted", "receipt_id": receipt_id, "updated_at": now})
            txn.update(rb_ref, {"status": "consumed", "consumed_at": now, "updated_at": now})
            result = {
                "ok": True,
                "receipt_id": receipt_id,
                "case_id": case_id,
                "po": order["po"],
                "unit": order["unit"],
                "totals": totals.as_dict(),
                "stock_after": {"available": stock_after["available"], "held": stock_after["held"]},
                "posted_at": now.isoformat(),
            }
            txn.set(op_ref, {"payload_hash": payload_hash, "actor": actor.uid, "result": result, "at": now})
            self._audit(
                txn,
                site_id,
                actor,
                "receipt_posted",
                receipt_id=receipt_id,
                case_id=case_id,
                ref=ref,
                operation_id=operation_id,
            )
            if "post_after_writes" in self.faults:
                raise RuntimeError("injected fault after staging writes")
            return result

        try:
            result = run(self.db.transaction(max_attempts=POST_TXN_ATTEMPTS))
        except (ValueError, gexc.Aborted) as exc:
            # Concurrent posts for one shipment can keep aborting each other until the client gives up.
            # Nothing was written; a retry with the same operation ID is safe.
            if isinstance(exc, ValueError) and "Failed to commit transaction" not in str(exc):
                raise
            raise DomainError(
                "ledger_busy", "The ledger was busy. Retry with the same operation ID.", retryable=True
            ) from exc
        if "post_after_commit" in self.faults:
            raise ConnectionError("injected fault: response dropped after commit")
        return result

    # ------------------------------------------------------------------ reads
    def get_receipt(
        self, actor: Actor, site_id: str, receipt_id: str | None = None, po: str | None = None
    ) -> dict:
        actor.require_site(site_id)
        if not receipt_id and po:
            order_snap = self.col(site_id, "orders").document(po).get()
            if not order_snap.exists:
                raise DomainError("order_not_found", f"No order {po} at this site", po=po)
            receipt_id = order_snap.to_dict().get("receipt_id")
            if not receipt_id:
                return {"ok": True, "status": "not_posted", "po": po}
        if not receipt_id:
            raise DomainError("receipt_not_found", "Give a receipt ID or PO")
        snap = self.col(site_id, "receipts").document(receipt_id).get()
        if not snap.exists:
            raise DomainError("receipt_not_found", "Receipt not found", receipt_id=receipt_id)
        receipt = snap.to_dict()
        case = None
        if receipt.get("case_id"):
            case_snap = self.col(site_id, "cases").document(receipt["case_id"]).get()
            case = case_snap.to_dict() if case_snap.exists else None
        stock = self.col(site_id, "stock").document(receipt["sku"]).get().to_dict()
        return {
            "ok": True,
            "status": "posted",
            "receipt": receipt,
            "case": case,
            "stock": {"available": stock["available"], "held": stock["held"]} if stock else None,
        }

    def list_receipts(self, actor: Actor, site_id: str) -> list[dict]:
        actor.require_site(site_id)
        return sorted(
            (s.to_dict() for s in self.col(site_id, "receipts").stream()),
            key=lambda r: r["posted_at"],
            reverse=True,
        )

    def list_stock(self, actor: Actor, site_id: str) -> list[dict]:
        actor.require_site(site_id)
        return [s.to_dict() for s in self.col(site_id, "stock").stream()]

    def list_movements(self, actor: Actor, site_id: str) -> list[dict]:
        actor.require_site(site_id)
        return sorted(
            (s.to_dict() for s in self.col(site_id, "movements").stream()),
            key=lambda m: m["at"],
            reverse=True,
        )

    def list_cases(self, actor: Actor, site_id: str) -> list[dict]:
        actor.require_site(site_id)
        actor.require_role("supervisor")
        return sorted(
            (s.to_dict() for s in self.col(site_id, "cases").stream()),
            key=lambda c: c["created_at"],
            reverse=True,
        )

    def list_audit(self, actor: Actor, site_id: str, limit: int = 200) -> list[dict]:
        actor.require_site(site_id)
        actor.require_role("supervisor")
        query = self.col(site_id, "audit").order_by("at", direction=firestore.Query.DESCENDING).limit(limit)
        return [s.to_dict() for s in query.stream()]

    def counts(self, site_id: str) -> dict[str, int]:
        """Database-level counts used by tests and the trace view."""
        return {
            name: sum(1 for _ in self.col(site_id, name).stream())
            for name in ("receipts", "receipt_keys", "movements", "cases", "operations")
        }

    def export_receipts_csv(self, actor: Actor, site_id: str) -> str:
        receipts = self.list_receipts(actor, site_id)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "receipt_id",
                "posted_at_utc",
                "po",
                "shipment_id",
                "sku",
                "item",
                "unit",
                "expected",
                "delivered",
                "damaged",
                "available",
                "held",
                "missing",
                "case_id",
                "receiver_uid",
                "channel",
                "adjustments",
            ]
        )
        for r in receipts:
            writer.writerow(
                [
                    r["receipt_id"],
                    r["posted_at"].isoformat(),
                    r["po"],
                    r["shipment_id"],
                    r["sku"],
                    r["item_name"],
                    r["unit"],
                    r["expected"],
                    r["delivered"],
                    r["damaged"],
                    r["available"],
                    r["held"],
                    r["missing"],
                    r.get("case_id") or "",
                    r["receiver_uid"],
                    r["channel"],
                    len(r.get("adjustments", [])),
                ]
            )
        return buf.getvalue()

    # ------------------------------------------------------------------ supervisor actions
    def _case_txn_prelude(
        self, txn: firestore.Transaction, site_id: str, case_id: str
    ) -> tuple[firestore.DocumentReference, dict]:
        ref = self.col(site_id, "cases").document(case_id)
        snap = ref.get(transaction=txn)
        if not snap.exists:
            raise DomainError("case_not_found", "Case not found", case_id=case_id)
        return ref, snap.to_dict()

    def acknowledge_case(self, actor: Actor, site_id: str, case_id: str, note: str = "") -> dict:
        actor.require_site(site_id)
        actor.require_role("supervisor")

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            ref, case = self._case_txn_prelude(txn, site_id, case_id)
            if case["status"] not in {"open", "acknowledged"}:
                raise DomainError("case_closed", f"Case is {case['status']}")
            now = utcnow()
            history = case["history"] + [
                {"at": now.isoformat(), "by": actor.uid, "action": "acknowledged", "note": note}
            ]
            txn.update(ref, {"status": "acknowledged", "history": history, "updated_at": now})
            self._audit(txn, site_id, actor, "case_acknowledged", case_id=case_id, note=note)
            case.update(status="acknowledged", history=history)
            return case

        return run(self.db.transaction())

    def move_held(self, actor: Actor, site_id: str, case_id: str, qty: int, action: str, reason: str) -> dict:
        """Release held units to available stock, or write them off. Supervisor only."""
        actor.require_site(site_id)
        actor.require_role("supervisor")
        if action not in {"release", "write_off"}:
            raise DomainError("invalid_action", "action must be release or write_off")
        if not domain.is_count(qty) or qty == 0:
            raise DomainError("invalid_count", "Quantity must be a positive whole number")
        if not reason.strip():
            raise DomainError("reason_required", "A reason is required")

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            ref, case = self._case_txn_prelude(txn, site_id, case_id)
            stock_ref = self.col(site_id, "stock").document(case["sku"])
            stock = stock_ref.get(transaction=txn).to_dict()
            if case["status"] == "resolved":
                raise DomainError("case_closed", "Case is resolved")
            if qty > case["held_remaining"] or qty > stock["held"]:
                raise DomainError(
                    "exceeds_held", f"Only {case['held_remaining']} held units remain on this case"
                )
            now = utcnow()
            stock_update = {
                "held": stock["held"] - qty,
                "version": stock.get("version", 0) + 1,
                "updated_at": now,
            }
            movements = [("held", -qty)]
            if action == "release":
                stock_update["available"] = stock["available"] + qty
                movements.append(("available", qty))
            else:
                stock_update["written_off"] = stock.get("written_off", 0) + qty
            txn.update(stock_ref, stock_update)
            for bucket, delta in movements:
                txn.set(
                    self.col(site_id, "movements").document(
                        f"M-{case_id}-{action}-{short_code(4)}-{bucket[0].upper()}"
                    ),
                    {
                        "receipt_id": case["receipt_id"],
                        "case_id": case_id,
                        "sku": case["sku"],
                        "unit": case["unit"],
                        "bucket": bucket,
                        "qty": delta,
                        "kind": action,
                        "at": now,
                        "by": actor.uid,
                        "reason": reason,
                    },
                )
            history = case["history"] + [
                {"at": now.isoformat(), "by": actor.uid, "action": action, "qty": qty, "reason": reason}
            ]
            txn.update(
                ref, {"held_remaining": case["held_remaining"] - qty, "history": history, "updated_at": now}
            )
            self._audit(txn, site_id, actor, f"held_{action}", case_id=case_id, qty=qty, reason=reason)
            case.update(held_remaining=case["held_remaining"] - qty, history=history)
            return case

        return run(self.db.transaction())

    def record_adjustment(
        self, actor: Actor, site_id: str, receipt_id: str, delivered: int, damaged: int, reason: str
    ) -> dict:
        """Compensating adjustment after posting. The original receipt quantities never change."""
        actor.require_site(site_id)
        actor.require_role("supervisor")
        if not reason.strip():
            raise DomainError("reason_required", "A reason is required")
        if not (domain.is_count(delivered) and domain.is_count(damaged)) or damaged > delivered:
            raise DomainError("invalid_count", "Counts must be whole numbers with damaged <= delivered")

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            r_ref = self.col(site_id, "receipts").document(receipt_id)
            r_snap = r_ref.get(transaction=txn)
            if not r_snap.exists:
                raise DomainError("receipt_not_found", "Receipt not found", receipt_id=receipt_id)
            receipt = r_snap.to_dict()
            stock_ref = self.col(site_id, "stock").document(receipt["sku"])
            stock = stock_ref.get(transaction=txn).to_dict()
            case_ref = (
                self.col(site_id, "cases").document(receipt["case_id"]) if receipt.get("case_id") else None
            )
            case = case_ref.get(transaction=txn).to_dict() if case_ref is not None else None
            new = domain.compute_totals(receipt["expected"], delivered, damaged)
            eff = receipt["effective"]
            d_avail, d_held = new.available - eff["available"], new.held - eff["held"]
            if stock["available"] + d_avail < 0 or stock["held"] + d_held < 0:
                raise DomainError(
                    "insufficient_stock", "Adjustment would make stock negative; release or write off first"
                )
            if case is not None and case["held_remaining"] + d_held < 0:
                raise DomainError(
                    "insufficient_stock", "Adjustment exceeds the held units remaining on the case"
                )
            now = utcnow()
            adj_id = f"ADJ-{short_code(4)}"
            adjustment = {
                "adjustment_id": adj_id,
                "at": now.isoformat(),
                "by": actor.uid,
                "reason": reason,
                "from": eff,
                "to": {
                    "delivered": new.delivered,
                    "damaged": new.damaged,
                    "available": new.available,
                    "held": new.held,
                    "missing": new.missing,
                },
            }
            txn.update(
                r_ref,
                {"adjustments": receipt.get("adjustments", []) + [adjustment], "effective": adjustment["to"]},
            )
            txn.update(
                stock_ref,
                {
                    "available": stock["available"] + d_avail,
                    "held": stock["held"] + d_held,
                    "version": stock.get("version", 0) + 1,
                    "updated_at": now,
                },
            )
            for bucket, delta in (("available", d_avail), ("held", d_held)):
                if delta:
                    txn.set(
                        self.col(site_id, "movements").document(
                            f"M-{receipt_id}-{adj_id}-{bucket[0].upper()}"
                        ),
                        {
                            "receipt_id": receipt_id,
                            "case_id": receipt.get("case_id"),
                            "sku": receipt["sku"],
                            "unit": receipt["unit"],
                            "bucket": bucket,
                            "qty": delta,
                            "kind": "adjustment",
                            "at": now,
                            "by": actor.uid,
                            "reason": reason,
                        },
                    )
            if case is not None:
                history = case["history"] + [
                    {
                        "at": now.isoformat(),
                        "by": actor.uid,
                        "action": "adjustment",
                        "adjustment_id": adj_id,
                        "reason": reason,
                    }
                ]
                txn.update(
                    case_ref,
                    {
                        "held_remaining": case["held_remaining"] + d_held,
                        "history": history,
                        "updated_at": now,
                    },
                )
            self._audit(
                txn,
                site_id,
                actor,
                "receipt_adjusted",
                receipt_id=receipt_id,
                adjustment_id=adj_id,
                reason=reason,
                delta_available=d_avail,
                delta_held=d_held,
            )
            return {"ok": True, "receipt_id": receipt_id, "adjustment": adjustment}

        return run(self.db.transaction())

    def request_adjustment(
        self,
        actor: Actor,
        site_id: str,
        receipt_id: str,
        delivered: int | None,
        damaged: int | None,
        note: str,
    ) -> dict:
        """A receiver reports a correction after posting. Stock does not change until a supervisor adjusts."""
        actor.require_site(site_id)
        actor.require_role("receiver")

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            r_snap = self.col(site_id, "receipts").document(receipt_id).get(transaction=txn)
            if not r_snap.exists:
                raise DomainError("receipt_not_found", "Receipt not found", receipt_id=receipt_id)
            receipt = r_snap.to_dict()
            now = utcnow()
            request = {
                "at": now.isoformat(),
                "by": actor.uid,
                "delivered": delivered,
                "damaged": damaged,
                "note": note[:300],
            }
            if receipt.get("case_id"):
                case_ref = self.col(site_id, "cases").document(receipt["case_id"])
                case = case_ref.get(transaction=txn).to_dict()
                txn.update(
                    case_ref,
                    {
                        "adjustment_requests": case.get("adjustment_requests", []) + [request],
                        "updated_at": now,
                    },
                )
                case_id = receipt["case_id"]
            else:
                case_id = f"ADJREQ-{receipt_id}"
                txn.set(
                    self.col(site_id, "cases").document(case_id),
                    {
                        "case_id": case_id,
                        "kind": "adjustment_request",
                        "receipt_id": receipt_id,
                        "po": receipt["po"],
                        "sku": receipt["sku"],
                        "item_name": receipt["item_name"],
                        "unit": receipt["unit"],
                        "status": "open",
                        "reasons": [{"code": "receiver_correction"}],
                        "held_remaining": 0,
                        "summary_en": f"Receiver reported a correction to {receipt_id}.",
                        "summary_hi": f"Receiver ne {receipt_id} mein sudhaar bataya.",
                        "adjustment_requests": [request],
                        "history": [{"at": now.isoformat(), "by": actor.uid, "action": "opened_by_receiver"}],
                        "created_at": now,
                        "updated_at": now,
                    },
                    merge=True,
                )
            self._audit(txn, site_id, actor, "adjustment_requested", receipt_id=receipt_id, case_id=case_id)
            return {"ok": True, "receipt_id": receipt_id, "case_id": case_id, "status": "awaiting_supervisor"}

        return run(self.db.transaction())

    def resolve_case(self, actor: Actor, site_id: str, case_id: str, resolution: str, reason: str) -> dict:
        actor.require_site(site_id)
        actor.require_role("supervisor")
        if resolution not in RESOLUTIONS:
            raise DomainError("invalid_resolution", f"resolution must be one of {sorted(RESOLUTIONS)}")
        if not reason.strip():
            raise DomainError("reason_required", "A reason is required")

        @firestore.transactional
        def run(txn: firestore.Transaction) -> dict:
            ref, case = self._case_txn_prelude(txn, site_id, case_id)
            draft_ref = (
                self.col(site_id, "drafts").document(case["draft_id"])
                if case.get("kind") == "pre_post_review"
                else None
            )
            draft_snap = draft_ref.get(transaction=txn) if draft_ref is not None else None
            if case["status"] in {"resolved", "withdrawn"}:
                raise DomainError("case_closed", f"Case is {case['status']}")
            if case.get("held_remaining", 0) > 0:
                raise DomainError(
                    "held_stock_unresolved", "Release or write off the held units before resolving"
                )
            now = utcnow()
            history = case["history"] + [
                {
                    "at": now.isoformat(),
                    "by": actor.uid,
                    "action": "resolved",
                    "resolution": resolution,
                    "reason": reason,
                }
            ]
            txn.update(
                ref,
                {
                    "status": "resolved",
                    "resolution": resolution,
                    "resolution_reason": reason,
                    "resolved_by": actor.uid,
                    "resolved_at": now,
                    "history": history,
                    "updated_at": now,
                },
            )
            if (
                draft_snap is not None
                and draft_snap.exists
                and draft_snap.to_dict()["status"] == "needs_review"
            ):
                txn.update(draft_ref, {"status": "closed", "updated_at": now})
            self._audit(
                txn, site_id, actor, "case_resolved", case_id=case_id, resolution=resolution, reason=reason
            )
            case.update(status="resolved", resolution=resolution, history=history)
            return case

        return run(self.db.transaction())


def _case_summary_en(order: dict, totals: domain.Totals) -> str:
    parts = [
        f"{order['po']} {order['item_name']}: {totals.delivered} of {totals.expected} {order['unit']}s delivered."
    ]
    if totals.damaged:
        parts.append(f"{totals.damaged} damaged {order['unit']}s held for inspection.")
    if totals.missing:
        parts.append(f"{totals.missing} {order['unit']} missing; reconcile with supplier.")
    parts.append(f"{totals.available} entered available stock.")
    return " ".join(parts)


def _case_summary_hi(order: dict, totals: domain.Totals) -> str:
    item = order.get("item_name_hi", order["item_name"])
    parts = [f"{order['po']} {item}: {totals.expected} mein se {totals.delivered} {order['unit']} aaye."]
    if totals.damaged:
        parts.append(f"{totals.damaged} damaged {order['unit']} inspection ke liye hold par.")
    if totals.missing:
        parts.append(f"{totals.missing} {order['unit']} kam aaya; supplier se milaan karein.")
    parts.append(f"{totals.available} available stock mein gaye.")
    return " ".join(parts)
