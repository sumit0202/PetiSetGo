"""HTTP + WebSocket checks through FastAPI against the emulator (scripted transport only)."""

import json

import anyio
import pytest
from fastapi.testclient import TestClient

from app import auth
from app.config import Settings
from app.main import create_app
from tests.conftest import EMULATOR, PROJECT

pytestmark = pytest.mark.emulator

ORIGIN = {"origin": "http://localhost:5173"}
SITE = "sabzi-depot"


def as_user(uid):
    return {"X-Local-User": uid}


@pytest.fixture
def client(db, settings, demo_site):
    with TestClient(create_app(settings, db)) as c:
        yield c


def receive(ws, timeout=20.0):
    """WebSocketTestSession.receive() has no timeout; fail the test instead of hanging."""

    async def _receive():
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    return ws.portal.call(_receive)


def read_until(ws, predicate, ack=True, limit=4000):
    for _ in range(limit):
        frame = receive(ws)
        if frame.get("type") == "websocket.close":
            raise AssertionError(f"socket closed: {frame}")
        if frame.get("text") is None:
            continue
        msg = json.loads(frame["text"])
        if ack and msg["type"] == "turn_complete":
            ws.send_text(json.dumps({"type": "playback_done", "turn": msg["turn"]}))
        if predicate(msg):
            return msg
    raise AssertionError("predicate never matched")


def say(ws, text):
    ws.send_text(json.dumps({"type": "text", "text": text}))


def state_where(fn):
    return lambda m: m["type"] == "state" and fn(m)


def test_identity_and_role_boundaries(client):
    assert client.get(f"/api/sites/{SITE}/orders").status_code == 401
    assert client.get(f"/api/sites/{SITE}/orders", headers=as_user("u-nobody")).status_code == 401
    assert client.get(f"/api/sites/{SITE}/orders", headers=as_user("u-kabir")).status_code == 403
    assert client.get(f"/api/sites/{SITE}/cases", headers=as_user("u-rina")).status_code == 403
    assert (
        client.post(
            f"/api/sites/{SITE}/cases/X/held",
            json={"action": "release", "qty": 1, "reason": "r"},
            headers=as_user("u-rina"),
        ).status_code
        == 403
    )
    assert client.post("/api/admin/reset", headers=as_user("u-rina")).status_code == 403
    orders = client.get(f"/api/sites/{SITE}/orders", headers=as_user("u-rina")).json()
    assert {o["po"] for o in orders} == {"PO-1042", "PO-1047"}
    other = client.get("/api/sites/mandi-two/orders", headers=as_user("u-kabir")).json()
    assert other[0]["po"] == "PO-1042" and other[0]["expected_qty"] == 15  # same PO number, different site
    cfg = client.get("/api/config").json()
    assert cfg["app_env"] == "local" and any(u["uid"] == "u-arjun" for u in cfg["local_users"])


def test_hosted_mode_rejects_local_identities(db, demo_site, monkeypatch):
    hosted = Settings(
        app_env="hosted",
        iap_audience="/projects/1/apps/test",
        firestore_emulator_host=EMULATOR,
        google_cloud_project=PROJECT,
    )
    with TestClient(create_app(hosted, db)) as c:
        assert c.get(f"/api/sites/{SITE}/orders", headers=as_user("u-rina")).status_code == 401
        assert c.get(f"/api/sites/{SITE}/orders?user=u-arjun").status_code == 401
        assert c.get(f"/api/sites/{SITE}/orders").status_code == 401
        assert c.get("/api/config").json()["local_users"] == []
        monkeypatch.setattr(
            auth,
            "verify_iap_assertion",
            lambda token, aud: {"email": "rina@sabzi-depot.example", "iss": auth.IAP_ISSUER},
        )
        assert (
            c.get(f"/api/sites/{SITE}/orders", headers={"x-goog-iap-jwt-assertion": "signed"}).status_code
            == 403
        )
        db.collection("users").document("u-real").set(
            {
                "display_name": "Real Receiver",
                "role": "receiver",
                "site_ids": [SITE],
                "email": "real@example.com",
                "local_only": False,
            }
        )
        monkeypatch.setattr(
            auth,
            "verify_iap_assertion",
            lambda token, aud: {"email": "real@example.com", "iss": auth.IAP_ISSUER},
        )
        assert (
            c.get(f"/api/sites/{SITE}/orders", headers={"x-goog-iap-jwt-assertion": "signed"}).status_code
            == 200
        )
        with c.websocket_connect(f"/ws/voice?mode=scripted&site={SITE}&user=u-rina", headers=ORIGIN) as ws:
            err = read_until(ws, lambda m: m["type"] == "error")
            assert err["code"] == "unauthenticated"
    db.collection("users").document("u-real").delete()


def test_websocket_demo_flow_and_supervisor_view(client):
    url = f"/ws/voice?mode=scripted&site={SITE}&user=u-rina&language=hinglish"
    with client.websocket_connect(url, headers=ORIGIN) as ws:
        session = read_until(ws, lambda m: m["type"] == "session")
        assert session["session_id"].startswith("SCR-") and session["transport"] == "scripted-rehearsal"
        say(ws, "PO one-zero-four-two, tamatar ki delivery.")
        read_until(
            ws, lambda m: m["type"] == "transcript" and m["role"] == "model" and "20 crate" in m["text"]
        )
        say(ws, "Unnees crate aaye hain, do damaged hain")
        read_until(ws, state_where(lambda m: (m["readback"] or {}).get("status") == "playing"), ack=False)
        say(ws, "Ruko, do nahi, teen damaged hain")
        read_until(ws, lambda m: m["type"] == "interrupted", ack=False)
        done = read_until(ws, state_where(lambda m: (m["readback"] or {}).get("status") == "completed"))
        assert done["readback"]["revision"] == 2 and done["readback"]["totals"]["available"] == 16
        ref = done["readback"]["ref"]
        say(ws, "Haan, ab sahi hai. Receipt post karo.")
        posted = read_until(ws, lambda m: m["type"] == "receipt_posted")
        receipt_id = posted["receipt_id"]
        assert (
            posted["totals"]["available"] == 16
            and posted["totals"]["held"] == 3
            and posted["totals"]["missing"] == 1
        )
        ws.send_text(
            json.dumps(
                {"type": "metric", "kind": "post_time", "value_ms": 412.5, "details": {"method": "test"}}
            )
        )
        read_until(ws, lambda m: m["type"] == "trace" and m["event"]["kind"] == "metric")
        ws.send_text(json.dumps({"type": "stop"}))

    sup = as_user("u-arjun")
    receipts = client.get(f"/api/sites/{SITE}/receipts", headers=sup).json()
    assert [r["receipt_id"] for r in receipts] == [receipt_id]
    cases = client.get(f"/api/sites/{SITE}/cases", headers=sup).json()
    assert len(cases) == 1 and cases[0]["receipt_id"] == receipt_id
    counts = client.get(f"/api/sites/{SITE}/counts", headers=sup).json()
    assert (
        counts["counts"]["receipts"] == 1
        and counts["stock"][0]["available"] == 16
        and counts["stock"][0]["held"] == 3
    )
    csv_text = client.get(f"/api/sites/{SITE}/receipts.csv", headers=sup).text
    assert receipt_id in csv_text and csv_text.splitlines()[0].startswith("receipt_id,")

    trace = client.get(
        f"/api/sites/{SITE}/sessions/{session['session_id']}/trace", headers=as_user("u-rina")
    ).json()
    kinds = [e["kind"] for e in trace["events"]]
    assert "interruption" in kinds and "receipt_posted" in kinds
    assert (
        client.get(
            f"/api/sites/{SITE}/sessions/{session['session_id']}/trace", headers=as_user("u-dev")
        ).status_code
        == 403
    )

    replay = client.post(
        f"/api/sites/{SITE}/receipts/commit",
        json={"confirmation_ref": ref, "operation_id": f"OP-{session['session_id']}-{ref}"},
        headers=as_user("u-rina"),
    )
    assert (
        replay.status_code == 200
        and replay.json()["receipt_id"] == receipt_id
        and replay.json()["idempotent_replay"]
    )
    other_op = client.post(
        f"/api/sites/{SITE}/receipts/commit",
        json={"confirmation_ref": ref, "operation_id": "OP-someone-else-123"},
        headers=as_user("u-rina"),
    )
    assert other_op.status_code == 409 and other_op.json()["code"] == "already_posted"
    assert client.get(f"/api/sites/{SITE}/counts", headers=sup).json()["counts"]["cases"] == 1

    with client.websocket_connect(f"/ws/voice?mode=scripted&site={SITE}&user=u-dev", headers=ORIGIN) as ws:
        read_until(ws, lambda m: m["type"] == "session")
        say(ws, "PO 1042")
        reply = read_until(ws, lambda m: m["type"] == "transcript" and m["role"] == "model")
        assert "pehle hi receive" in reply["text"] and receipt_id in reply["text"]


def test_reconnect_mid_draft_resumes_and_requires_fresh_readback(client):
    url = f"/ws/voice?mode=scripted&site={SITE}&user=u-rina"
    with client.websocket_connect(url, headers=ORIGIN) as ws:
        read_until(ws, lambda m: m["type"] == "session")
        say(ws, "PO 1042")
        read_until(ws, lambda m: m["type"] == "turn_complete")
        say(ws, "Unnees crate aaye hain, do damaged hain")
        first = read_until(ws, state_where(lambda m: (m["readback"] or {}).get("status") == "completed"))
    latest = client.get(f"/api/sites/{SITE}/drafts/latest", headers=as_user("u-rina")).json()["draft"]
    assert (latest["delivered"], latest["damaged"], latest["status"]) == (19, 2, "open")

    with client.websocket_connect(f"{url}&resume_draft={latest['draft_id']}", headers=ORIGIN) as ws:
        session = read_until(ws, lambda m: m["type"] == "session")
        assert session["draft"]["delivered"] == 19
        fresh = read_until(ws, state_where(lambda m: (m["readback"] or {}).get("status") == "completed"))
        assert fresh["readback"]["ref"] != first["readback"]["ref"]
        say(ws, "haan")
        posted = read_until(ws, lambda m: m["type"] == "receipt_posted")
        assert posted["totals"]["available"] == 17
    stock = client.get(f"/api/sites/{SITE}/stock", headers=as_user("u-rina")).json()[0]
    assert (stock["available"], stock["held"]) == (17, 2)


def test_websocket_rejections(client, db):
    with client.websocket_connect(f"/ws/voice?mode=scripted&site={SITE}&user=u-kabir", headers=ORIGIN) as ws:
        assert read_until(ws, lambda m: m["type"] == "error")["code"] == "wrong_site"
    with client.websocket_connect(f"/ws/voice?mode=scripted&site={SITE}&user=u-arjun", headers=ORIGIN) as ws:
        assert read_until(ws, lambda m: m["type"] == "error")["code"] == "forbidden"
    with client.websocket_connect(
        f"/ws/voice?mode=scripted&site={SITE}&user=u-rina", headers={"origin": "https://evil.example"}
    ) as ws:
        assert read_until(ws, lambda m: m["type"] == "error")["code"] == "forbidden"
    db.collection("config").document("usage").set({"live_paused": True})
    with client.websocket_connect(f"/ws/voice?mode=live&site={SITE}&user=u-rina", headers=ORIGIN) as ws:
        assert read_until(ws, lambda m: m["type"] == "error")["code"] == "usage_stopped"
    db.collection("config").document("usage").delete()


def test_live_mode_without_credentials_fails_visibly(client, monkeypatch, tmp_path):
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "missing.json"))
    with client.websocket_connect(f"/ws/voice?mode=live&site={SITE}&user=u-rina", headers=ORIGIN) as ws:
        session = read_until(ws, lambda m: m["type"] == "session")
        assert session["session_id"].startswith("LIVE-") and session["transport"] == "gemini-live"
        err = read_until(ws, lambda m: m["type"] == "error")
        assert err["code"] == "provider_error" and err["retryable"] and "credentials" in err["message"]
    sessions = client.get(f"/api/sites/{SITE}/sessions", headers=as_user("u-rina")).json()
    failed = next(s for s in sessions if s["session_id"] == session["session_id"])
    assert failed["status"] == "failed" and failed["mode"] == "live"
    usage = client.get(f"/api/usage/summary?site={SITE}", headers=as_user("u-arjun")).json()
    assert usage["failed_live_sessions"] >= 1 and usage["model_usd_per_receipt"] is None


def test_manual_entry_path_and_metrics(client):
    rina = as_user("u-rina")
    sid = client.post(f"/api/sites/{SITE}/manual/sessions", headers=rina).json()["session_id"]
    draft = client.post(
        f"/api/sites/{SITE}/manual/drafts", json={"po": "PO-1047", "session_id": sid}, headers=rina
    ).json()
    draft = client.post(
        f"/api/sites/{SITE}/manual/drafts/{draft['draft_id']}/counts",
        json={"expected_revision": 0, "delivered": 12, "damaged": 1},
        headers=rina,
    ).json()
    rb = client.post(f"/api/sites/{SITE}/manual/drafts/{draft['draft_id']}/readback", headers=rina).json()
    assert rb["status"] == "completed"
    posted = client.post(
        f"/api/sites/{SITE}/readbacks/{rb['confirmation_ref']}/confirm",
        json={"operation_id": f"OP-{sid}-manual", "session_id": sid},
        headers=rina,
    ).json()
    assert posted["totals"]["available"] == 11
    assert client.post(
        f"/api/sites/{SITE}/metrics",
        json={"session_id": sid, "mode": "manual", "kind": "e2e_receiving", "value_ms": 41000},
        headers=rina,
    ).json()["ok"]
    summary = client.get(f"/api/sites/{SITE}/metrics/summary", headers=rina).json()
    assert summary["by_mode"]["manual"]["e2e_receiving"]["n"] == 1
    assert summary["by_mode"]["live"]["reply_latency"]["status"] == "not measured"
    assert "speaker" in client.get(f"/api/sites/{SITE}/metrics.csv", headers=rina).text.splitlines()[0]
