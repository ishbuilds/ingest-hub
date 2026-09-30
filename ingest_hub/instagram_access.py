"""Public-first Instagram media access with a lazy authenticated fallback.

Public GraphQL is attempted for every media lookup.  The session-authenticated
private API is initialized only after public access fails.  Access is serialized
because capture.py can call ingestion from multiple worker threads and
instagrapi clients are stateful.
"""
from __future__ import annotations

import os
import threading


class InstagramAccessError(RuntimeError):
    """Both public lookup and the configured authenticated fallback failed."""


_lock = threading.RLock()
_public_client = None
_authenticated_client = None


def _new_client():
    from instagrapi import Client

    client = Client()
    client.delay_range = [2, 5]
    return client


def _get_public_client():
    global _public_client
    if _public_client is None:
        _public_client = _new_client()
    return _public_client


def _get_authenticated_client():
    global _authenticated_client
    if _authenticated_client is not None:
        return _authenticated_client

    session_id = os.environ.get("INSTAGRAM_SESSION_ID", "").strip()
    if not session_id:
        raise InstagramAccessError(
            "Public Instagram lookup failed and INSTAGRAM_SESSION_ID is not "
            "configured for authenticated fallback"
        )

    client = _new_client()
    try:
        client.login_by_sessionid(session_id)
    except Exception as exc:
        raise InstagramAccessError(
            "Public Instagram lookup failed and authenticated fallback login failed "
            f"({type(exc).__name__})"
        ) from exc
    _authenticated_client = client
    return client


def _fetch_media_by_pk_locked(media_pk):
    public = _get_public_client()
    public_error_type = "unknown"
    try:
        return public.media_info_gql(media_pk)
    except Exception as public_exc:
        public_error_type = type(public_exc).__name__
        print(
            "[instagram] public media lookup failed "
            f"({public_error_type}); trying authenticated fallback",
            flush=True,
        )

    authenticated = _get_authenticated_client()
    try:
        # Be explicit about the private/mobile endpoint. Calling media_info()
        # on an authenticated client would prefer private access first anyway,
        # but the explicit method makes the fallback order durable.
        return authenticated.media_info_v1(media_pk)
    except Exception as auth_exc:
        raise InstagramAccessError(
            "Public and authenticated Instagram media lookups both failed "
            f"(public={public_error_type}, "
            f"authenticated={type(auth_exc).__name__})"
        ) from auth_exc


def fetch_media_from_url(url: str):
    """Resolve a URL and fetch media public-first, then authenticated."""
    with _lock:
        media_pk = _get_public_client().media_pk_from_url(url)
        return _fetch_media_by_pk_locked(media_pk)


def fetch_media_by_pk(media_pk):
    """Fetch a known media PK public-first, then authenticated."""
    with _lock:
        return _fetch_media_by_pk_locked(media_pk)


def authenticated_fallback_configured() -> bool:
    """Return whether complete-coverage fallback credentials are present."""
    return bool(os.environ.get("INSTAGRAM_SESSION_ID", "").strip())


def reset_clients() -> None:
    """Drop cached clients; intended for tests and credential rotation."""
    global _public_client, _authenticated_client
    with _lock:
        _public_client = None
        _authenticated_client = None
