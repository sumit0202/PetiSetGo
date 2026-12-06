import os
import uuid

import httpx
import pytest
from google.cloud import firestore

from app import seed
from app.config import Settings
from app.identity import Actor
from app.receiving import ReceivingService
from app.store import utcnow

EMULATOR = os.environ.get("FIRESTORE_EMULATOR_HOST")
PROJECT = "demo-petisetgo"


def pytest_collection_modifyitems(items):
    for item in items:
        if "emulator" in item.keywords and not EMULATOR:
            item.add_marker(
                pytest.mark.skip(reason="FIRESTORE_EMULATOR_HOST is not set; run via `npm run test:server`")
            )


@pytest.fixture(scope="session")
def db():
    httpx.delete(
        f"http://{EMULATOR}/emulator/v1/projects/{PROJECT}/databases/(default)/documents", timeout=10
    )
    return firestore.Client(project=PROJECT)


@pytest.fixture(scope="session")
def settings():
    return Settings(
        app_env="local",
        firestore_emulator_host=EMULATOR,
        google_cloud_project=PROJECT,
        consent_wait_ms=150,
        readback_ttl_seconds=120,
    )


@pytest.fixture
def svc(db):
    return ReceivingService(db, readback_ttl_seconds=120)


@pytest.fixture
def site(db):
    """A fresh, isolated copy of the demo site for one test."""
    site_id = f"t-{uuid.uuid4().hex[:8]}"
    seed.seed_site(db, site_id, "Test Depot (fictional)", seed.demo_orders())
    return site_id


@pytest.fixture
def receiver(site):
    return Actor(uid="u-rina", role="receiver", site_ids=(site,), display_name="Rina")


@pytest.fixture
def receiver2(site):
    return Actor(uid="u-dev", role="receiver", site_ids=(site,), display_name="Dev")


@pytest.fixture
def supervisor(site):
    return Actor(uid="u-arjun", role="supervisor", site_ids=(site,), display_name="Arjun")


@pytest.fixture
def demo_site(db):
    """The shared demo site, wiped and re-seeded (used by API and WebSocket tests)."""
    for site_id in (seed.DEMO_SITE, seed.OTHER_SITE):
        seed.wipe_site(db, site_id)
    db.collection("config").document("usage").delete()
    seed.seed_all(db)
    return seed.DEMO_SITE


def confirm_readback(
    svc: ReceivingService, actor: Actor, site: str, ref: str, session: str, text: str = "haan, sahi hai"
) -> None:
    """Simulate a read-back that finished playing, followed by an affirmative user turn."""
    svc.transition_readback(site, ref, "playing", {"pending_playback"}, turn=1)
    svc.transition_readback(site, ref, "completed", {"playing"}, completed_at=utcnow())
    svc.record_consent(actor, site, ref, session, "voice_transcript", text)


def drafted(
    svc: ReceivingService,
    actor: Actor,
    site: str,
    delivered: int,
    damaged: int,
    session: str = "S1",
    po: str = "PO-1042",
):
    draft = svc.open_draft(actor, site, po, session)
    return svc.set_draft_counts(
        actor, site, draft["draft_id"], session, draft["revision"], delivered=delivered, damaged=damaged
    )


def confirmed(
    svc: ReceivingService,
    actor: Actor,
    site: str,
    delivered: int,
    damaged: int,
    session: str = "S1",
    po: str = "PO-1042",
):
    draft = drafted(svc, actor, site, delivered, damaged, session, po)
    ref = svc.prepare_readback(actor, site, draft["draft_id"], session)["confirmation_ref"]
    confirm_readback(svc, actor, site, ref, session)
    return draft, ref


def stock(svc: ReceivingService, site: str, sku: str = "TOM-CRATE") -> tuple[int, int]:
    doc = svc.col(site, "stock").document(sku).get().to_dict()
    return doc["available"], doc["held"]
