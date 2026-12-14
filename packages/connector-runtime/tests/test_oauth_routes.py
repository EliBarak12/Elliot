"""HTTP tests for the per-user connect routes (auth boundary 2).

Covers the reported issue: a caller must not be able to write a credential into
another user's vault slot by naming that user's id.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from elliot_connector_runtime import oauth_routes
from elliot_connector_runtime.connect_link import mint_connect_token
from elliot_connector_runtime.credential_resolver import ExecutorPool
from elliot_connector_runtime.oauth_store import CredentialVault, StoredCredential
from elliot_core.types import AuthConfig, ConnectorConfig, OAuth2Config, SourceConfig

SLUG = "mailbox"


def _key_source() -> SourceConfig:
    return SourceConfig(
        id="crm",
        name="CRM",
        type="rest",
        url="https://api.example.com/crm",
        auth=AuthConfig(type="api_key", scope="per_user", secret_key="api_key"),
    )


def _oauth_source() -> SourceConfig:
    return SourceConfig(
        id="mail",
        name="MailBox",
        type="rest",
        url="https://api.example.com/messages",
        auth=AuthConfig(
            type="oauth2",
            scope="per_user",
            secret_key="access_token",
            oauth2=OAuth2Config(
                authorization_url="https://auth.example.com/authorize",
                token_url="https://auth.example.com/token",
                scopes=["mail.read"],
                client_id_secret="{{ env:CID }}",
                client_secret_secret="{{ env:CSECRET }}",
            ),
        ),
    )


def _shared_source() -> SourceConfig:
    return SourceConfig(
        id="pub",
        name="Public",
        type="rest",
        url="https://api.example.com/pub",
        auth=AuthConfig(type="api_key", scope="shared", secret_key="k"),
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, CredentialVault]:
    monkeypatch.setenv("ELLIOT_VAULT_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("ELLIOT_PUBLIC_URL", "http://testserver")
    config = ConnectorConfig(
        name="MailBox",
        slug=SLUG,
        version="1.0.0",
        sources=[_key_source(), _oauth_source(), _shared_source()],
        tools=[],
    )
    secrets = {"CID": "client-id", "CSECRET": "client-secret"}
    vault = CredentialVault(":memory:")
    pool = ExecutorPool(config, secrets, vault=vault)
    app = FastAPI()
    oauth_routes.register_oauth_routes(app, config, secrets, vault, pool)
    return TestClient(app), vault


def _link(user: str, source: str = "crm") -> str:
    return mint_connect_token(user, SLUG, source)


# ── the reported attack ───────────────────────────────────────────────────────


def test_apikey_ignores_user_field_and_rejects_without_link(
    env: tuple[TestClient, CredentialVault],
) -> None:
    client, vault = env
    vault.put(StoredCredential("victim", SLUG, "crm", "api_key", "victim-real-key"))
    r = client.post("/oauth/apikey/crm", data={"user": "victim", "token": "attacker-key"})
    assert r.status_code == 403
    assert vault.get("victim", SLUG, "crm").secret == "victim-real-key"  # type: ignore[union-attr]


def test_apikey_with_own_link_cannot_target_victim(
    env: tuple[TestClient, CredentialVault],
) -> None:
    client, vault = env
    vault.put(StoredCredential("victim", SLUG, "crm", "api_key", "victim-real-key"))
    r = client.post(
        "/oauth/apikey/crm",
        data={"connect": _link("attacker"), "user": "victim", "token": "attacker-key"},
    )
    assert r.status_code == 200
    assert vault.get("victim", SLUG, "crm").secret == "victim-real-key"  # type: ignore[union-attr]
    assert vault.get("attacker", SLUG, "crm").secret == "attacker-key"  # type: ignore[union-attr]


def test_start_ignores_user_query(env: tuple[TestClient, CredentialVault]) -> None:
    client, _ = env
    r = client.get("/oauth/start/crm", params={"user": "victim"})
    assert r.status_code == 403
    assert "connect link" in r.text


# ── api-key happy path + error paths ──────────────────────────────────────────


def test_apikey_form_carries_link_not_user(env: tuple[TestClient, CredentialVault]) -> None:
    client, _ = env
    link = _link("alice")
    r = client.get("/oauth/start/crm", params={"token": link})
    assert r.status_code == 200
    assert f"name='connect' value='{link}'" in r.text
    assert "name='user'" not in r.text
    assert "alice" in r.text


def test_apikey_stores_for_link_user(env: tuple[TestClient, CredentialVault]) -> None:
    client, vault = env
    r = client.post("/oauth/apikey/crm", data={"connect": _link("alice"), "token": "k-1"})
    assert r.status_code == 200
    assert "Connected" in r.text
    assert vault.get("alice", SLUG, "crm").secret == "k-1"  # type: ignore[union-attr]


def test_apikey_link_is_single_use(env: tuple[TestClient, CredentialVault]) -> None:
    client, vault = env
    link = _link("alice")
    assert (
        client.post("/oauth/apikey/crm", data={"connect": link, "token": "k-1"}).status_code == 200
    )
    r = client.post("/oauth/apikey/crm", data={"connect": link, "token": "k-2"})
    assert r.status_code == 403
    assert "already used" in r.text
    assert vault.get("alice", SLUG, "crm").secret == "k-1"  # type: ignore[union-attr]
    # The start page refuses a used link too.
    assert client.get("/oauth/start/crm", params={"token": link}).status_code == 403


def test_apikey_expired_link_is_410(env: tuple[TestClient, CredentialVault]) -> None:
    client, vault = env
    expired = mint_connect_token("alice", SLUG, "crm", ttl_s=-1)
    r = client.post("/oauth/apikey/crm", data={"connect": expired, "token": "k"})
    assert r.status_code == 410
    assert vault.get("alice", SLUG, "crm") is None


def test_apikey_link_for_other_source_rejected(env: tuple[TestClient, CredentialVault]) -> None:
    client, vault = env
    r = client.post("/oauth/apikey/crm", data={"connect": _link("alice", "mail"), "token": "k"})
    assert r.status_code == 403
    assert vault.get("alice", SLUG, "crm") is None


def test_apikey_blank_token_rejected_without_consuming_link(
    env: tuple[TestClient, CredentialVault],
) -> None:
    client, vault = env
    link = _link("alice")
    assert (
        client.post("/oauth/apikey/crm", data={"connect": link, "token": "  "}).status_code == 400
    )
    assert vault.get("alice", SLUG, "crm") is None
    assert client.post("/oauth/apikey/crm", data={"connect": link, "token": "k"}).status_code == 200


@pytest.mark.parametrize("source", ["nope", "pub"])
def test_unknown_or_shared_source_404(env: tuple[TestClient, CredentialVault], source: str) -> None:
    client, _ = env
    link = _link("alice", source)
    assert client.get(f"/oauth/start/{source}", params={"token": link}).status_code == 404
    r = client.post(f"/oauth/apikey/{source}", data={"connect": link, "token": "k"})
    assert r.status_code == 404
    assert client.get(f"/oauth/status/{source}", params={"token": link}).status_code == 404


# ── oauth2 flow ───────────────────────────────────────────────────────────────


def _start_oauth(client: TestClient, user: str) -> str:
    r = client.get(
        "/oauth/start/mail", params={"token": _link(user, "mail")}, follow_redirects=False
    )
    assert r.status_code == 302
    return parse_qs(urlparse(r.headers["location"]).query)["state"][0]


@pytest.fixture
def fake_exchange(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _exchange(oauth2: Any, **kw: Any) -> StoredCredential:
        calls.append(kw)
        return StoredCredential(kw["user_id"], kw["connector"], kw["source_id"], "oauth2", "at")

    monkeypatch.setattr(oauth_routes, "exchange_code", _exchange)
    return calls


def test_oauth_start_requires_link(env: tuple[TestClient, CredentialVault]) -> None:
    client, _ = env
    r = client.get("/oauth/start/mail", params={"user": "victim"}, follow_redirects=False)
    assert r.status_code == 403


def test_oauth_callback_binds_link_user(
    env: tuple[TestClient, CredentialVault], fake_exchange: list[dict[str, Any]]
) -> None:
    client, vault = env
    state = _start_oauth(client, "alice")
    r = client.get("/oauth/callback/mail", params={"code": "c", "state": state})
    assert r.status_code == 200
    assert fake_exchange[0]["user_id"] == "alice"
    assert vault.get("alice", SLUG, "mail").secret == "at"  # type: ignore[union-attr]


def test_oauth_link_single_use_across_parallel_starts(
    env: tuple[TestClient, CredentialVault], fake_exchange: list[dict[str, Any]]
) -> None:
    client, _ = env
    link = _link("alice", "mail")
    states = [
        parse_qs(
            urlparse(
                client.get(
                    "/oauth/start/mail", params={"token": link}, follow_redirects=False
                ).headers["location"]
            ).query
        )["state"][0]
        for _ in range(2)
    ]
    assert (
        client.get("/oauth/callback/mail", params={"code": "c", "state": states[0]}).status_code
        == 200
    )
    r = client.get("/oauth/callback/mail", params={"code": "c", "state": states[1]})
    assert r.status_code == 403
    assert len(fake_exchange) == 1


def test_oauth_callback_unknown_state(env: tuple[TestClient, CredentialVault]) -> None:
    client, _ = env
    r = client.get("/oauth/callback/mail", params={"code": "c", "state": "forged"})
    assert r.status_code == 400


def test_oauth_callback_provider_error(env: tuple[TestClient, CredentialVault]) -> None:
    client, _ = env
    r = client.get("/oauth/callback/mail", params={"error": "access_denied"})
    assert r.status_code == 400


def test_oauth_exchange_failure_does_not_consume_link(
    env: tuple[TestClient, CredentialVault], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, vault = env

    async def _boom(oauth2: Any, **kw: Any) -> StoredCredential:
        raise RuntimeError("upstream down")

    monkeypatch.setattr(oauth_routes, "exchange_code", _boom)
    link = _link("alice", "mail")
    r = client.get("/oauth/start/mail", params={"token": link}, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    assert (
        client.get("/oauth/callback/mail", params={"code": "c", "state": state}).status_code == 502
    )
    assert vault.get("alice", SLUG, "mail") is None
    # Link still usable for a retry.
    assert (
        client.get("/oauth/start/mail", params={"token": link}, follow_redirects=False).status_code
        == 302
    )


# ── status ────────────────────────────────────────────────────────────────────


def test_status_requires_link(env: tuple[TestClient, CredentialVault]) -> None:
    client, _ = env
    r = client.get("/oauth/status/crm", params={"user": "victim"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "AUTH_CONNECT_LINK_MISSING"


def test_status_reports_link_user(env: tuple[TestClient, CredentialVault]) -> None:
    client, vault = env
    link = _link("alice")
    assert client.get("/oauth/status/crm", params={"token": link}).json()["connected"] is False
    vault.put(StoredCredential("alice", SLUG, "crm", "api_key", "k"))
    body = client.get("/oauth/status/crm", params={"token": link}).json()
    assert body["connected"] is True
    assert "user" not in body
