"""Database-level checks of the receipt ledger against the Firestore emulator."""

import threading
import time
from datetime import timedelta

import pytest

from app.errors import DomainError
from app.identity import Actor
from app.receiving import ReceivingService
from app.store import utcnow
from tests.conftest import confirm_readback, confirmed, drafted, stock

pytestmark = pytest.mark.emulator


def codes(fn):
    with pytest.raises(DomainError) as exc:
        fn()
    return exc.value.code


def test_happy_path_with_correction_posts_exactly_once(svc, site, receiver):
    draft = drafted(svc, receiver, site, 19, 2)
    assert draft["totals"] == {
        "expected": 20,
        "delivered": 19,
        "damaged": 2,
        "available": 17,
        "held": 2,
        "missing": 1,
        "over": 0,
    }
    old_ref = svc.prepare_readback(receiver, site, draft["draft_id"], "S1")["confirmation_ref"]
    assert stock(svc, site) == (0, 0)

    revised = svc.set_draft_counts(receiver, site, draft["draft_id"], "S1", draft["revision"], damaged=3)
    assert (
        revised["delivered"] == 19
        and revised["damaged"] == 3
        and revised["revision"] == draft["revision"] + 1
    )
    assert svc.get_readback(site, old_ref)["status"] == "superseded"
    assert (
        codes(lambda: svc.record_consent(receiver, site, old_ref, "S1", "voice_transcript", "haan"))
        == "readback_superseded"
    )

    ref = svc.prepare_readback(receiver, site, draft["draft_id"], "S1")["confirmation_ref"]
    confirm_readback(svc, receiver, site, ref, "S1")
    result = svc.post_receipt(receiver, site, ref, "op-happy-0001", "S1")

    assert result["receipt_id"].startswith("R-1042-")
    assert (
        result["totals"]["available"] == 16
        and result["totals"]["held"] == 3
        and result["totals"]["missing"] == 1
    )
    assert stock(svc, site) == (16, 3)
    assert svc.counts(site) == {"receipts": 1, "receipt_keys": 1, "movements": 2, "cases": 1, "operations": 1}
    saved = svc.get_receipt(receiver, site, po="PO-1042")
    assert saved["receipt"]["receipt_id"] == result["receipt_id"]
    reasons = {r["code"]: r["qty"] for r in saved["case"]["reasons"]}
    assert reasons == {"shortage": 1, "damage": 3}
    assert saved["case"]["status"] == "open" and saved["case"]["held_remaining"] == 3
    assert saved["receipt"]["delivered"] == 19  # missing crate never enters stock
    assert codes(lambda: svc.post_receipt(receiver, site, old_ref, "op-old-ref-01", "S1")) == "already_posted"


def test_short_delivery_without_damage(svc, site, receiver):
    _, ref = confirmed(svc, receiver, site, 17, 0)
    result = svc.post_receipt(receiver, site, ref, "op-short-0001", "S1")
    assert stock(svc, site) == (17, 0)
    case = svc.get_receipt(receiver, site, receipt_id=result["receipt_id"])["case"]
    assert [r["code"] for r in case["reasons"]] == ["shortage"]


def test_full_undamaged_delivery_has_no_case(svc, site, receiver):
    _, ref = confirmed(svc, receiver, site, 20, 0)
    result = svc.post_receipt(receiver, site, ref, "op-full-00001", "S1")
    assert result["case_id"] is None
    assert stock(svc, site) == (20, 0)
    assert svc.counts(site)["cases"] == 0 and svc.counts(site)["movements"] == 1


def test_replay_returns_original_receipt(svc, site, receiver):
    _, ref = confirmed(svc, receiver, site, 19, 3)
    first = svc.post_receipt(receiver, site, ref, "op-replay-001", "S1")
    again = svc.post_receipt(receiver, site, ref, "op-replay-001", "S1")
    assert again["receipt_id"] == first["receipt_id"] and again["idempotent_replay"] is True
    assert stock(svc, site) == (16, 3)
    assert svc.counts(site)["receipts"] == 1 and svc.counts(site)["cases"] == 1


def test_conflicting_operation_reuse_and_new_operation_after_post(svc, site, receiver):
    _, ref = confirmed(svc, receiver, site, 19, 3)
    svc.post_receipt(receiver, site, ref, "op-conflict-1", "S1")
    _, other_ref = confirmed(svc, receiver, site, 12, 0, session="S2", po="PO-1047")
    assert (
        codes(lambda: svc.post_receipt(receiver, site, other_ref, "op-conflict-1", "S2"))
        == "operation_conflict"
    )
    assert codes(lambda: svc.post_receipt(receiver, site, ref, "op-different-2", "S1")) == "already_posted"
    assert svc.counts(site)["receipts"] == 1


def test_concurrent_commits_from_two_sessions_post_once(svc, site, receiver, receiver2):
    _, ref_a = confirmed(svc, receiver, site, 19, 3, session="SA")
    _, ref_b = confirmed(svc, receiver2, site, 18, 1, session="SB")
    results: dict[str, object] = {}
    barrier = threading.Barrier(2)

    def post(name, actor, ref, session):
        barrier.wait()
        try:
            results[name] = svc.post_receipt(actor, site, ref, f"op-concurrent-{name}", session)
        except DomainError as exc:
            results[name] = exc.code
        except Exception as exc:  # noqa: BLE001 - surface anything unexpected in the assertion
            results[name] = repr(exc)

    threads = [
        threading.Thread(target=post, args=("a", receiver, ref_a, "SA")),
        threading.Thread(target=post, args=("b", receiver2, ref_b, "SB")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    oks = [r for r in results.values() if isinstance(r, dict)]
    assert len(oks) == 1, results
    assert sorted(r for r in results.values() if isinstance(r, str)) == ["already_posted"]
    counts = svc.counts(site)
    assert counts["receipts"] == 1 and counts["receipt_keys"] == 1
    winner = oks[0]["totals"]
    assert stock(svc, site) == (winner["available"], winner["held"])


def test_five_concurrent_sessions_never_double_post(svc, site, receiver):
    refs = [(f"S{i}", confirmed(svc, receiver, site, 19, 3, session=f"S{i}")[1]) for i in range(5)]
    results: dict[str, object] = {}
    barrier = threading.Barrier(len(refs))

    def post(session, ref):
        barrier.wait()
        try:
            results[session] = svc.post_receipt(receiver, site, ref, f"op-many-{session}", session)
        except DomainError as exc:
            results[session] = exc.code
        except Exception as exc:  # noqa: BLE001
            results[session] = repr(exc)

    threads = [threading.Thread(target=post, args=(s, r)) for s, r in refs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert svc.counts(site)["receipts"] <= 1, results
    others = [r for r in results.values() if not isinstance(r, dict)]
    assert set(others) <= {"already_posted", "ledger_busy"}, results
    for session, ref in refs:
        if results[session] == "ledger_busy":
            try:
                svc.post_receipt(receiver, site, ref, f"op-many-{session}", session)
            except DomainError as exc:
                assert exc.code in {"already_posted", "ledger_busy"}
    assert svc.counts(site)["receipts"] == 1 and svc.counts(site)["receipt_keys"] == 1
    assert stock(svc, site) == (16, 3)


def test_dropped_response_after_commit_then_retry(svc, site, receiver):
    _, ref = confirmed(svc, receiver, site, 19, 3)
    svc.faults.add("post_after_commit")
    with pytest.raises(ConnectionError):
        svc.post_receipt(receiver, site, ref, "op-dropped-01", "S1")
    svc.faults.clear()
    saved = svc.get_receipt(receiver, site, po="PO-1042")
    assert saved["status"] == "posted"
    retry = svc.post_receipt(receiver, site, ref, "op-dropped-01", "S1")
    assert retry["receipt_id"] == saved["receipt"]["receipt_id"] and retry["idempotent_replay"]
    assert stock(svc, site) == (16, 3) and svc.counts(site)["cases"] == 1


def test_failed_transaction_halfway_leaves_nothing(svc, site, receiver):
    _, ref = confirmed(svc, receiver, site, 19, 3)
    svc.faults.add("post_after_writes")
    with pytest.raises(RuntimeError):
        svc.post_receipt(receiver, site, ref, "op-halfway-01", "S1")
    svc.faults.clear()
    assert svc.counts(site) == {"receipts": 0, "receipt_keys": 0, "movements": 0, "cases": 0, "operations": 0}
    assert stock(svc, site) == (0, 0)
    assert svc.get_readback(site, ref)["status"] == "completed"
    assert svc.list_orders(receiver, site)[0]["status"] == "open"
    svc.post_receipt(receiver, site, ref, "op-halfway-01", "S1")
    assert stock(svc, site) == (16, 3) and svc.counts(site)["receipts"] == 1


def test_posting_requires_completed_readback_and_consent(svc, site, receiver):
    draft = drafted(svc, receiver, site, 19, 3)
    ref = svc.prepare_readback(receiver, site, draft["draft_id"], "S1")["confirmation_ref"]
    assert (
        codes(lambda: svc.post_receipt(receiver, site, ref, "op-pending-01", "S1"))
        == "readback_not_completed"
    )
    svc.transition_readback(site, ref, "playing", {"pending_playback"}, turn=1)
    svc.transition_readback(site, ref, "interrupted", {"playing"})
    assert (
        codes(lambda: svc.post_receipt(receiver, site, ref, "op-interr-01", "S1")) == "readback_interrupted"
    )

    ref2 = svc.prepare_readback(receiver, site, draft["draft_id"], "S1")["confirmation_ref"]
    svc.transition_readback(site, ref2, "playing", {"pending_playback"}, turn=2)
    svc.transition_readback(site, ref2, "completed", {"playing"}, completed_at=utcnow())
    assert (
        codes(lambda: svc.post_receipt(receiver, site, ref2, "op-noconsent", "S1")) == "no_affirmative_turn"
    )
    assert codes(lambda: svc.post_receipt(receiver, site, ref2, "op-wrongsess", "S9")) == "forbidden"
    assert stock(svc, site) == (0, 0) and svc.counts(site)["receipts"] == 0


def test_expired_readback_rejected(db, site, receiver):
    short = ReceivingService(db, readback_ttl_seconds=1)
    draft = drafted(short, receiver, site, 19, 3)
    ref = short.prepare_readback(receiver, site, draft["draft_id"], "S1")["confirmation_ref"]
    short.transition_readback(site, ref, "playing", {"pending_playback"}, turn=1)
    short.transition_readback(site, ref, "completed", {"playing"}, completed_at=utcnow())
    time.sleep(1.2)
    assert (
        codes(lambda: short.record_consent(receiver, site, ref, "S1", "voice_transcript", "haan"))
        == "readback_expired"
    )
    short.col(site, "readbacks").document(ref).update(
        {"consent_at": utcnow(), "expires_at": utcnow() - timedelta(seconds=1)}
    )
    assert codes(lambda: short.post_receipt(receiver, site, ref, "op-expired-01", "S1")) == "readback_expired"


def test_over_delivery_goes_to_review_and_cannot_post(svc, site, receiver):
    draft = drafted(svc, receiver, site, 22, 0)
    assert draft["status"] == "needs_review" and draft["review_reasons"] == ["over_delivery"]
    assert (
        codes(lambda: svc.prepare_readback(receiver, site, draft["draft_id"], "S1"))
        == "needs_supervisor_review"
    )
    review = svc.col(site, "cases").document(f"REV-{draft['draft_id']}").get().to_dict()
    assert review["kind"] == "pre_post_review" and review["status"] == "open"
    fixed = svc.set_draft_counts(receiver, site, draft["draft_id"], "S1", draft["revision"], delivered=20)
    assert fixed["status"] == "open"
    assert (
        svc.col(site, "cases").document(f"REV-{draft['draft_id']}").get().to_dict()["status"] == "withdrawn"
    )
    assert stock(svc, site) == (0, 0)


def test_excess_damage_rejected_without_new_revision(svc, site, receiver):
    draft = drafted(svc, receiver, site, 19, 2)
    assert (
        codes(
            lambda: svc.set_draft_counts(
                receiver, site, draft["draft_id"], "S1", draft["revision"], damaged=25
            )
        )
        == "damage_exceeds_delivery"
    )
    assert svc.get_draft(receiver, site, draft["draft_id"])["revision"] == draft["revision"]


def test_unit_mismatch_needs_clarification_then_review(svc, site, receiver):
    draft = svc.open_draft(receiver, site, "PO-1042", "S1")
    assert (
        codes(
            lambda: svc.set_draft_counts(receiver, site, draft["draft_id"], "S1", 0, damaged=3, unit="kilo")
        )
        == "unit_mismatch"
    )
    ok = svc.set_draft_counts(receiver, site, draft["draft_id"], "S1", 0, damaged=3, unit="crates")
    assert ok["damaged"] == 3 and ok["status"] == "open"
    insisted = svc.set_draft_counts(
        receiver,
        site,
        draft["draft_id"],
        "S1",
        ok["revision"],
        delivered=19,
        unit="kg",
        unit_confirmed_by_worker=True,
    )
    assert insisted["status"] == "needs_review" and "unit_mismatch" in insisted["review_reasons"]


def test_correction_to_delivered_only_keeps_damage(svc, site, receiver):
    draft = drafted(svc, receiver, site, 19, 2)
    revised = svc.set_draft_counts(receiver, site, draft["draft_id"], "S1", draft["revision"], delivered=18)
    assert (revised["delivered"], revised["damaged"]) == (18, 2)
    assert revised["totals"]["missing"] == 2 and revised["totals"]["available"] == 16


def test_stale_revision_rejected(svc, site, receiver):
    draft = drafted(svc, receiver, site, 19, 2)
    assert (
        codes(lambda: svc.set_draft_counts(receiver, site, draft["draft_id"], "S1", 0, damaged=3))
        == "revision_conflict"
    )


def test_unknown_and_already_posted_orders(svc, site, receiver):
    assert codes(lambda: svc.open_draft(receiver, site, "PO-9999", "S1")) == "order_not_found"
    assert svc.lookup_order(receiver, site, po="9999")["status"] == "not_found"
    _, ref = confirmed(svc, receiver, site, 20, 0)
    svc.post_receipt(receiver, site, ref, "op-posted-001", "S1")
    assert codes(lambda: svc.open_draft(receiver, site, "PO-1042", "S2")) == "already_posted"
    assert svc.lookup_order(receiver, site, po="1042")["status"] == "already_received"


def test_ambiguous_item_lookup(svc, site, receiver):
    res = svc.lookup_order(receiver, site, item="tamatar ki delivery")
    assert res["status"] == "ambiguous" and {m["po"] for m in res["matches"]} == {"PO-1042", "PO-1047"}
    assert svc.lookup_order(receiver, site, po="PO one-zero-four-two")["order"]["expected_qty"] == 20


def test_correction_after_posting_uses_adjustment_path(svc, site, receiver, supervisor):
    draft, ref = confirmed(svc, receiver, site, 19, 3)
    posted = svc.post_receipt(receiver, site, ref, "op-adjust-001", "S1")
    assert (
        codes(
            lambda: svc.set_draft_counts(
                receiver, site, draft["draft_id"], "S1", draft["revision"], damaged=4
            )
        )
        == "receipt_already_posted"
    )
    req = svc.request_adjustment(receiver, site, posted["receipt_id"], None, 4, "one more crate was damaged")
    assert req["case_id"] == posted["case_id"] and stock(svc, site) == (16, 3)
    assert (
        codes(lambda: svc.record_adjustment(receiver, site, posted["receipt_id"], 19, 4, "x")) == "forbidden"
    )
    assert (
        codes(lambda: svc.record_adjustment(supervisor, site, posted["receipt_id"], 19, 4, "  "))
        == "reason_required"
    )
    adj = svc.record_adjustment(
        supervisor, site, posted["receipt_id"], 19, 4, "Inspection found one more damaged crate"
    )
    assert adj["adjustment"]["to"]["held"] == 4
    assert stock(svc, site) == (15, 4)
    receipt = svc.get_receipt(supervisor, site, receipt_id=posted["receipt_id"])["receipt"]
    assert (
        receipt["damaged"] == 3 and receipt["effective"]["damaged"] == 4
    )  # original stays, effective changes
    kinds = [m["kind"] for m in svc.list_movements(supervisor, site)]
    assert kinds.count("adjustment") == 2
    assert any(a["action"] == "receipt_adjusted" for a in svc.list_audit(supervisor, site))


def test_supervisor_case_workflow_and_role_checks(svc, site, receiver, supervisor):
    _, ref = confirmed(svc, receiver, site, 19, 3)
    case_id = svc.post_receipt(receiver, site, ref, "op-case-00001", "S1")["case_id"]
    assert codes(lambda: svc.list_cases(receiver, site)) == "forbidden"
    assert codes(lambda: svc.acknowledge_case(receiver, site, case_id)) == "forbidden"
    assert codes(lambda: svc.move_held(receiver, site, case_id, 1, "release", "ok")) == "forbidden"
    assert codes(lambda: svc.resolve_case(receiver, site, case_id, "accepted_shortage", "ok")) == "forbidden"

    assert svc.acknowledge_case(supervisor, site, case_id, "checking")["status"] == "acknowledged"
    svc.move_held(supervisor, site, case_id, 1, "release", "Inspected: crate is sellable")
    assert stock(svc, site) == (17, 2)
    assert (
        codes(lambda: svc.resolve_case(supervisor, site, case_id, "credit_note_requested", "claim raised"))
        == "held_stock_unresolved"
    )
    assert codes(lambda: svc.move_held(supervisor, site, case_id, 5, "write_off", "rotten")) == "exceeds_held"
    svc.move_held(supervisor, site, case_id, 2, "write_off", "Crushed, not sellable")
    assert stock(svc, site) == (17, 0)
    assert (
        codes(lambda: svc.resolve_case(supervisor, site, case_id, "credit_note_requested", " "))
        == "reason_required"
    )
    resolved = svc.resolve_case(
        supervisor, site, case_id, "credit_note_requested", "Credit note requested from supplier"
    )
    assert resolved["status"] == "resolved"
    case = svc.col(site, "cases").document(case_id).get().to_dict()
    assert case["supplier_claim"] == "not_settled"  # the system never settles a supplier claim


def test_cross_site_reads_and_writes_denied(svc, site, receiver):
    outsider = Actor(uid="u-kabir", role="receiver", site_ids=("mandi-two",))
    outsider_sup = Actor(uid="u-meera", role="supervisor", site_ids=("mandi-two",))
    _, ref = confirmed(svc, receiver, site, 19, 3)
    assert codes(lambda: svc.lookup_order(outsider, site, po="1042")) == "wrong_site"
    assert codes(lambda: svc.post_receipt(outsider, site, ref, "op-outsider-1")) == "wrong_site"
    assert codes(lambda: svc.list_cases(outsider_sup, site)) == "wrong_site"
    assert codes(lambda: svc.open_draft(outsider, site, "PO-1042", "SX")) == "wrong_site"
    assert (
        codes(
            lambda: svc.post_receipt(
                Actor(uid="u-dev", role="receiver", site_ids=(site,)), site, ref, "op-other-rcv"
            )
        )
        == "forbidden"
    )
