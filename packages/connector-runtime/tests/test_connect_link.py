"""Tests for signed per-user connect links."""

from __future__ import annotations

import time

import pytest
from cryptography.fernet import Fernet

from elliot_connector_runtime import connect_link
from elliot_connector_runtime.connect_link import (
    ConnectLinkError,
    UsedLinks,
    mint_connect_token,
    verify_connect_token,
)


@pytest.fixture(autouse=True)
def _vault_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELLIOT_VAULT_KEY", Fernet.generate_key().decode())


def test_roundtrip_returns_bound_user() -> None:
    tok = mint_connect_token("alice", "mailbox", "mail")
    claims = verify_connect_token(tok, connector="mailbox", source_id="mail")
    assert claims.user_id == "alice"
    assert claims.connector == "mailbox"
    assert claims.source_id == "mail"
    assert claims.expires_at > time.time()


def test_missing_token_rejected() -> None:
    with pytest.raises(ConnectLinkError) as ei:
        verify_connect_token("", connector="mailbox", source_id="mail")
    assert ei.value.code == "AUTH_CONNECT_LINK_MISSING"


@pytest.mark.parametrize("bad", ["no-dot", "abc.def", "abc."])
def test_garbage_token_rejected(bad: str) -> None:
    with pytest.raises(ConnectLinkError) as ei:
        verify_connect_token(bad, connector="mailbox", source_id="mail")
    assert ei.value.code == "AUTH_CONNECT_LINK_INVALID"


def test_tampered_payload_rejected() -> None:
    alice = mint_connect_token("alice", "mailbox", "mail")
    mallory = mint_connect_token("mallory", "mailbox", "mail")
    # Alice's payload with Mallory's signature must not verify.
    forged = alice.split(".")[0] + "." + mallory.split(".")[1]
    with pytest.raises(ConnectLinkError) as ei:
        verify_connect_token(forged, connector="mailbox", source_id="mail")
    assert ei.value.code == "AUTH_CONNECT_LINK_INVALID"


def test_signed_with_other_key_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    tok = mint_connect_token("alice", "mailbox", "mail")
    monkeypatch.setenv("ELLIOT_VAULT_KEY", "a-different-key")
    with pytest.raises(ConnectLinkError) as ei:
        verify_connect_token(tok, connector="mailbox", source_id="mail")
    assert ei.value.code == "AUTH_CONNECT_LINK_INVALID"


def test_signed_but_unparseable_payload_rejected() -> None:
    body = connect_link._b64e(b"not json")
    tok = f"{body}.{connect_link._mac(body)}"
    with pytest.raises(ConnectLinkError) as ei:
        verify_connect_token(tok, connector="mailbox", source_id="mail")
    assert ei.value.code == "AUTH_CONNECT_LINK_INVALID"


@pytest.mark.parametrize(("connector", "source"), [("other", "mail"), ("mailbox", "other")])
def test_wrong_connector_or_source_rejected(connector: str, source: str) -> None:
    tok = mint_connect_token("alice", "mailbox", "mail")
    with pytest.raises(ConnectLinkError) as ei:
        verify_connect_token(tok, connector=connector, source_id=source)
    assert ei.value.code == "AUTH_CONNECT_LINK_INVALID"


def test_expired_token_rejected() -> None:
    tok = mint_connect_token("alice", "mailbox", "mail", ttl_s=-1)
    with pytest.raises(ConnectLinkError) as ei:
        verify_connect_token(tok, connector="mailbox", source_id="mail")
    assert ei.value.code == "AUTH_CONNECT_LINK_EXPIRED"


def test_ephemeral_key_is_stable_within_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELLIOT_VAULT_KEY", raising=False)
    monkeypatch.setattr(connect_link, "_ephemeral_key", None)
    tok = mint_connect_token("alice", "mailbox", "mail")
    assert verify_connect_token(tok, connector="mailbox", source_id="mail").user_id == "alice"


def test_used_links_tracks_and_sweeps() -> None:
    used = UsedLinks()
    live = verify_connect_token(
        mint_connect_token("alice", "mailbox", "mail"), connector="mailbox", source_id="mail"
    )
    assert used.is_used(live) is False
    used.mark_used(live)
    assert used.is_used(live) is True
    # An entry past its expiry is swept on the next check.
    used._used["stale"] = time.time() - 1
    used.is_used(live)
    assert "stale" not in used._used
