from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime
from typing import Any

from google.cloud import firestore

from .config import Settings

_ID_ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"


def short_code(length: int = 4) -> str:
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(length))


def utcnow() -> datetime:
    return datetime.now(UTC)


def jsonable(value: Any) -> Any:
    """Convert Firestore values (datetimes, nested maps) into JSON-safe data."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    return value


def make_client(settings: Settings) -> firestore.Client:
    """Create the Firestore client. Local identity mode refuses to run against a real database."""
    if settings.firestore_emulator_host:
        os.environ["FIRESTORE_EMULATOR_HOST"] = settings.firestore_emulator_host
    elif settings.app_env == "local":
        raise RuntimeError(
            "APP_ENV=local uses the role-toggle identity selector and must run against the Firestore "
            "emulator. Set FIRESTORE_EMULATOR_HOST (for example 127.0.0.1:8080)."
        )
    return firestore.Client(project=settings.google_cloud_project, database=settings.firestore_database)
