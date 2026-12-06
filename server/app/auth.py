"""Request identity.

local  : emulator-only identity selector (X-Local-User header or ?user= on the WebSocket). Only
         users flagged local_only can be selected, and the server refuses this mode without the
         Firestore emulator.
hosted : Identity-Aware Proxy in front of Cloud Run. The signed IAP assertion is verified and its
         email mapped to a users/{uid} role document. Local demo users are rejected.
"""

from __future__ import annotations

from collections.abc import Mapping

from .config import Settings
from .errors import DomainError
from .identity import Actor
from .receiving import ReceivingService

IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
IAP_ISSUER = "https://cloud.google.com/iap"


def verify_iap_assertion(assertion: str, audience: str) -> dict:
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token

    claims = id_token.verify_token(
        assertion, google_requests.Request(), audience=audience, certs_url=IAP_CERTS_URL
    )
    if claims.get("iss") != IAP_ISSUER:
        raise DomainError("unauthenticated", "Unexpected token issuer")
    return claims


def identify(
    settings: Settings, service: ReceivingService, headers: Mapping[str, str], query: Mapping[str, str]
) -> Actor:
    local_uid = headers.get("x-local-user") or query.get("user")
    if settings.app_env == "local" or settings.public_demo:
        if settings.app_env == "local" and not settings.uses_emulator:
            raise DomainError("unauthenticated", "Local identities require the Firestore emulator")
        if not local_uid:
            raise DomainError("unauthenticated", "Choose a local demo identity")
        actor = service.get_user(local_uid)
        if actor is None or not actor.local_only:
            raise DomainError("unauthenticated", "Unknown local demo identity")
        return actor

    if local_uid:
        raise DomainError("unauthenticated", "Local demo identities are not accepted by the hosted app")
    assertion = headers.get("x-goog-iap-jwt-assertion")
    if not assertion or not settings.iap_audience:
        raise DomainError("unauthenticated", "Sign in through Identity-Aware Proxy")
    claims = verify_iap_assertion(assertion, settings.iap_audience)
    email = str(claims.get("email", "")).lower()
    actor = service.find_user_by_email(email) if email else None
    if actor is None:
        raise DomainError("forbidden", "No PetiSetGo role is assigned to this account")
    if actor.local_only:
        raise DomainError("forbidden", "Local demo identities cannot sign in to the hosted app")
    return actor
