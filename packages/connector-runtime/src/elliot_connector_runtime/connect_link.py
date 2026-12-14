"""Signed, short-lived connect links for the per-user connect flow (auth boundary 2).

The runtime mints a link only when an *authenticated* MCP call for a user hits
``AUTH_REQUIRED``. The link carries that user id, the connector slug and the
source id, signed with an HMAC key derived from ``ELLIOT_VAULT_KEY`` and valid
for :data:`CONNECT_LINK_TTL_S` seconds. Every ``/oauth/*`` route derives the
user from a verified link — never from a query/form field — so a caller cannot
write a credential into another user's vault slot by naming their user id.

When ``ELLIOT_VAULT_KEY`` is unset a per-process random key is used; links then
do not survive a restart, which matches the ephemeral vault key in that mode.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass

import structlog

from elliot_core.errors import ElliotError

log = structlog.get_logger(__name__)

CONNECT_LINK_TTL_S = 900.0
_VAULT_KEY_ENV = "ELLIOT_VAULT_KEY"
_KDF_LABEL = b"elliot-connect-link-v1"

_ephemeral_key: bytes | None = None


class ConnectLinkError(ElliotError):
    """A connect link is missing, forged, expired, used, or for another source."""


@dataclass(frozen=True)
class ConnectClaims:
    """The verified contents of a connect link."""

    user_id: str
    connector: str
    source_id: str
    expires_at: float
    nonce: str


def _signing_key() -> bytes:
    global _ephemeral_key
    vault_key = os.environ.get(_VAULT_KEY_ENV, "").strip()
    if vault_key:
        return hmac.new(vault_key.encode("utf-8"), _KDF_LABEL, hashlib.sha256).digest()
    if _ephemeral_key is None:
        _ephemeral_key = secrets.token_bytes(32)
        log.warning(
            "connect_link.ephemeral_key",
            detail=f"{_VAULT_KEY_ENV} is unset — connect links will not survive a restart",
        )
    return _ephemeral_key


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(payload_b64: str) -> str:
    return _b64e(hmac.new(_signing_key(), payload_b64.encode("ascii"), hashlib.sha256).digest())


def mint_connect_token(
    user_id: str, connector: str, source_id: str, *, ttl_s: float = CONNECT_LINK_TTL_S
) -> str:
    """Return a signed token binding ``user_id`` to one connector source."""
    payload = {
        "u": user_id,
        "c": connector,
        "s": source_id,
        "e": time.time() + ttl_s,
        "n": secrets.token_urlsafe(12),
    }
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return f"{body}.{_mac(body)}"


def verify_connect_token(token: str, *, connector: str, source_id: str) -> ConnectClaims:
    """Verify ``token`` for this connector source and return its claims.

    Raises:
        ConnectLinkError: the token is missing, malformed, forged, expired, or
            was issued for a different connector or source.
    """
    if not token:
        raise ConnectLinkError(
            "AUTH_CONNECT_LINK_MISSING",
            "This connect page needs a connect link. Run the tool again from your "
            "agent and open the link it returns.",
        )
    body, sep, sig = token.partition(".")
    if not sep or not hmac.compare_digest(sig.encode("ascii", "replace"), _mac(body).encode()):
        raise ConnectLinkError(
            "AUTH_CONNECT_LINK_INVALID",
            "This connect link is not valid. Run the tool again from your agent "
            "to get a fresh link.",
        )
    try:
        data = json.loads(_b64d(body))
        claims = ConnectClaims(
            user_id=str(data["u"]),
            connector=str(data["c"]),
            source_id=str(data["s"]),
            expires_at=float(data["e"]),
            nonce=str(data["n"]),
        )
    except (ValueError, KeyError, TypeError, binascii.Error) as exc:
        # Signed but unparseable means a key/format mismatch, not user error.
        log.warning("connect_link.malformed", error=str(exc))
        raise ConnectLinkError(
            "AUTH_CONNECT_LINK_INVALID",
            "This connect link is not valid. Run the tool again from your agent "
            "to get a fresh link.",
        ) from exc
    if claims.connector != connector or claims.source_id != source_id:
        raise ConnectLinkError(
            "AUTH_CONNECT_LINK_INVALID",
            "This connect link was issued for a different source.",
        )
    if claims.expires_at < time.time():
        raise ConnectLinkError(
            "AUTH_CONNECT_LINK_EXPIRED",
            "This connect link has expired. Run the tool again from your agent "
            "to get a fresh link.",
        )
    return claims


class UsedLinks:
    """In-memory record of connect links that already completed a connect.

    Makes each link single-use per runtime process, so a link that leaks after
    the user connected cannot be replayed to overwrite their credential.
    """

    def __init__(self) -> None:
        self._used: dict[str, float] = {}

    def _sweep(self) -> None:
        now = time.time()
        for nonce in [n for n, exp in self._used.items() if exp < now]:
            self._used.pop(nonce, None)

    def is_used(self, claims: ConnectClaims) -> bool:
        self._sweep()
        return claims.nonce in self._used

    def mark_used(self, claims: ConnectClaims) -> None:
        self._used[claims.nonce] = claims.expires_at


__all__ = [
    "CONNECT_LINK_TTL_S",
    "ConnectClaims",
    "ConnectLinkError",
    "UsedLinks",
    "mint_connect_token",
    "verify_connect_token",
]
