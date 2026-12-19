"""OAuth sign-in layer that delegates the identity check to Google."""

import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import AnyUrl

from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from garmin_mcp import google_auth
from garmin_mcp.kvstore import MemoryStore

PUBLIC = "https://garmin.example.run.app"
GOOGLE_CLIENT = "google-client.apps.googleusercontent.com"


def _id_token(**claims):
    body = {
        "iss": "https://accounts.google.com",
        "aud": GOOGLE_CLIENT,
        "exp": 2_000_000_000,
        "email": "me@example.com",
        "email_verified": True,
    }
    body.update(claims)
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class FakeClock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


def _provider(id_token=None, clock=None):
    config = google_auth.GoogleAuthConfig(
        public_url=PUBLIC,
        allowed_emails=frozenset({"me@example.com"}),
        client_id=GOOGLE_CLIENT,
        client_secret="secret",
    )
    exchanged = []

    def exchange(cfg, code):
        exchanged.append(code)
        return {"id_token": id_token or _id_token()}

    provider = google_auth.GoogleOAuthProvider(
        config, MemoryStore(), exchange=exchange, clock=clock or FakeClock()
    )
    return provider, exchanged


def _client():
    return OAuthClientInformationFull(
        client_id="claude-client",
        redirect_uris=[AnyUrl("https://claude.ai/api/mcp/auth_callback")],
        token_endpoint_auth_method="none",
    )


def _params(verifier="v" * 50):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return AuthorizationParams(
        state="client-state",
        scopes=["garmin"],
        code_challenge=challenge,
        redirect_uri=AnyUrl("https://claude.ai/api/mcp/auth_callback"),
        redirect_uri_provided_explicitly=True,
    )


def _start(provider):
    client = _client()
    asyncio.run(provider.register_client(client))
    url = asyncio.run(provider.authorize(client, _params()))
    query = parse_qs(urlparse(url).query)
    assert url.startswith(google_auth.GOOGLE_AUTH_URL)
    assert query["redirect_uri"] == [PUBLIC + "/oauth/google/callback"]
    assert "login_hint" not in query
    return client, query["state"][0]


def test_full_sign_in_issues_tokens_that_verify_and_refresh():
    provider, exchanged = _provider()
    client, state = _start(provider)

    redirect = provider.complete_google_sign_in(state, "google-code")
    assert exchanged == ["google-code"]
    target = parse_qs(urlparse(redirect).query)
    assert redirect.startswith("https://claude.ai/api/mcp/auth_callback")
    assert target["state"] == ["client-state"]

    code = asyncio.run(provider.load_authorization_code(client, target["code"][0]))
    assert code.subject == "me@example.com"
    tokens = asyncio.run(provider.exchange_authorization_code(client, code))
    access = asyncio.run(provider.load_access_token(tokens.access_token))
    assert access.subject == "me@example.com" and access.scopes == ["garmin"]

    # Codes are single use.
    with pytest.raises(TokenError):
        asyncio.run(provider.exchange_authorization_code(client, code))

    refresh = asyncio.run(provider.load_refresh_token(client, tokens.refresh_token))
    rotated = asyncio.run(provider.exchange_refresh_token(client, refresh, []))
    assert rotated.access_token != tokens.access_token
    assert asyncio.run(provider.load_refresh_token(client, tokens.refresh_token)) is None


def test_state_is_single_use():
    provider, _ = _provider()
    _, state = _start(provider)
    provider.complete_google_sign_in(state, "code")
    with pytest.raises(ValueError, match="expired or unknown"):
        provider.complete_google_sign_in(state, "code")


@pytest.mark.parametrize(
    "claims",
    [
        {"email": "someone@else.com"},
        {"email_verified": False},
    ],
)
def test_other_accounts_are_refused(claims):
    provider, _ = _provider(id_token=_id_token(**claims))
    _, state = _start(provider)
    with pytest.raises(PermissionError):
        provider.complete_google_sign_in(state, "code")


@pytest.mark.parametrize("claims", [{"aud": "other-client"}, {"iss": "https://evil.example"}])
def test_tokens_for_other_audiences_are_refused(claims):
    provider, _ = _provider(id_token=_id_token(**claims))
    _, state = _start(provider)
    with pytest.raises(ValueError, match="not issued for this server"):
        provider.complete_google_sign_in(state, "code")


def test_access_tokens_expire():
    clock = FakeClock()
    provider, _ = _provider(clock=clock)
    client, state = _start(provider)
    redirect = provider.complete_google_sign_in(state, "code")
    code_value = parse_qs(urlparse(redirect).query)["code"][0]
    code = asyncio.run(provider.load_authorization_code(client, code_value))
    tokens = asyncio.run(provider.exchange_authorization_code(client, code))
    clock.now += google_auth.ACCESS_TTL + 1
    assert asyncio.run(provider.load_access_token(tokens.access_token)) is None


def test_only_hashes_are_stored():
    provider, _ = _provider()
    client, state = _start(provider)
    redirect = provider.complete_google_sign_in(state, "code")
    code_value = parse_qs(urlparse(redirect).query)["code"][0]
    code = asyncio.run(provider.load_authorization_code(client, code_value))
    tokens = asyncio.run(provider.exchange_authorization_code(client, code))
    dump = json.dumps(provider.store._data, default=str)
    assert tokens.access_token not in dump and tokens.refresh_token not in dump


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_PUBLIC_URL", "http://insecure")
    with pytest.raises(ValueError, match="https"):
        google_auth.config_from_env()
    monkeypatch.setenv("GARMIN_MCP_PUBLIC_URL", PUBLIC + "/")
    monkeypatch.setenv("GARMIN_MCP_ALLOWED_EMAILS", " Me@Example.com , ")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", GOOGLE_CLIENT)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "s")
    config = google_auth.config_from_env()
    assert config.public_url == PUBLIC
    assert config.allowed_emails == frozenset({"me@example.com"})
    settings = google_auth.auth_settings(config)
    assert str(settings.resource_server_url) == PUBLIC + "/mcp"


def test_mode_from_env(monkeypatch):
    monkeypatch.delenv("GARMIN_MCP_AUTH", raising=False)
    assert google_auth.mode_from_env() is None
    monkeypatch.setenv("GARMIN_MCP_AUTH", "Google")
    assert google_auth.mode_from_env() == "google"
    monkeypatch.setenv("GARMIN_MCP_AUTH", "basic")
    with pytest.raises(ValueError):
        google_auth.mode_from_env()


def test_clients_with_other_redirect_uris_are_refused():
    from mcp.server.auth.provider import AuthorizeError, RegistrationError

    provider, _ = _provider()
    evil = OAuthClientInformationFull(
        client_id="evil",
        redirect_uris=[AnyUrl("https://evil.example/cb")],
        token_endpoint_auth_method="none",
    )
    with pytest.raises(RegistrationError):
        asyncio.run(provider.register_client(evil))
    params = _params().model_copy(update={"redirect_uri": AnyUrl("https://evil.example/cb")})
    with pytest.raises(AuthorizeError):
        asyncio.run(provider.authorize(_client(), params))


def _signed_in_tokens(provider):
    client, state = _start(provider)
    redirect = provider.complete_google_sign_in(state, "code")
    code_value = parse_qs(urlparse(redirect).query)["code"][0]
    code = asyncio.run(provider.load_authorization_code(client, code_value))
    return client, asyncio.run(provider.exchange_authorization_code(client, code))


def test_removing_an_account_cuts_off_its_tokens():
    provider, _ = _provider()
    client, tokens = _signed_in_tokens(provider)
    provider.config = google_auth.GoogleAuthConfig(
        PUBLIC, frozenset({"someone@else.com"}), GOOGLE_CLIENT, "secret"
    )
    assert asyncio.run(provider.load_access_token(tokens.access_token)) is None
    assert asyncio.run(provider.load_refresh_token(client, tokens.refresh_token)) is None


def test_refresh_and_revoke_retire_the_old_access_token():
    provider, _ = _provider()
    client, tokens = _signed_in_tokens(provider)
    refresh = asyncio.run(provider.load_refresh_token(client, tokens.refresh_token))
    rotated = asyncio.run(provider.exchange_refresh_token(client, refresh, []))
    assert asyncio.run(provider.load_access_token(tokens.access_token)) is None

    new_refresh = asyncio.run(provider.load_refresh_token(client, rotated.refresh_token))
    asyncio.run(provider.revoke_token(new_refresh))
    assert asyncio.run(provider.load_access_token(rotated.access_token)) is None


def test_codes_are_not_stored_in_plain_text():
    provider, _ = _provider()
    client, state = _start(provider)
    redirect = provider.complete_google_sign_in(state, "code")
    code_value = parse_qs(urlparse(redirect).query)["code"][0]
    assert code_value not in json.dumps(provider.store._data, default=str)
