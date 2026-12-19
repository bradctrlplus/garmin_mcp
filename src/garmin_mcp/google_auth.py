"""OAuth sign-in layer for the HTTP transports, backed by Google sign-in.

claude.ai custom connectors (and other MCP clients) speak OAuth 2.1 with
dynamic client registration. This module makes the server its own OAuth
authorization server, using the MCP SDK's built-in endpoints, and hands the
"who are you" step to Google: a client is only issued a token after the person
signs in with a Google account listed in GARMIN_MCP_ALLOWED_EMAILS.

Configuration (all required when GARMIN_MCP_AUTH=google):

  GARMIN_MCP_PUBLIC_URL        https base URL of this server, e.g. the Cloud Run URL
  GARMIN_MCP_ALLOWED_EMAILS    comma-separated Google accounts allowed in
  GOOGLE_OAUTH_CLIENT_ID       OAuth client (type "Web application") from the
  GOOGLE_OAUTH_CLIENT_SECRET   Google Cloud console; *_FILE variants accepted

Its authorized redirect URI must be <GARMIN_MCP_PUBLIC_URL>/oauth/google/callback.

Optional:

  GARMIN_MCP_ALLOWED_REDIRECT_URIS  comma-separated redirect URIs that MCP
      clients may register and use; defaults to claude.ai's connector callback.
      A client with any other redirect URI is refused, so a sign-in can only
      ever hand its code back to a client you chose.

Removing an account from GARMIN_MCP_ALLOWED_EMAILS cuts off its existing
tokens on their next use.

Registered clients, pending sign-ins, codes and tokens live in the server's
store (kvstore.py); use GARMIN_MCP_STORE=firestore on Cloud Run so sign-ins
survive instance restarts. Tokens are stored only as SHA-256 hashes.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode

import anyio
import requests
from pydantic import AnyHttpUrl

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from garmin_mcp.token_utils import read_secret_env

SCOPE = "garmin"
CALLBACK_PATH = "/oauth/google/callback"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
DEFAULT_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)

PENDING_TTL = 10 * 60
CODE_TTL = 5 * 60
ACCESS_TTL = 60 * 60
REFRESH_TTL = 30 * 24 * 60 * 60

C_CLIENTS = "oauth_clients"
C_PENDING = "oauth_pending"
C_CODES = "oauth_codes"
C_ACCESS = "oauth_access"
C_REFRESH = "oauth_refresh"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _ttl_at(epoch_seconds: float) -> datetime.datetime:
    """Timestamp field for a Firestore TTL policy (delete_after) on each collection."""
    return datetime.datetime.fromtimestamp(epoch_seconds, datetime.timezone.utc)


@dataclass(frozen=True)
class GoogleAuthConfig:
    public_url: str
    allowed_emails: frozenset
    client_id: str
    client_secret: str
    allowed_redirect_uris: frozenset = frozenset(DEFAULT_REDIRECT_URIS)

    @property
    def callback_url(self) -> str:
        return self.public_url + CALLBACK_PATH


def mode_from_env() -> Optional[str]:
    """GARMIN_MCP_AUTH: unset/none -> None, google -> 'google'."""
    raw = os.getenv("GARMIN_MCP_AUTH", "").strip().lower()
    if raw in ("", "none", "off"):
        return None
    if raw == "google":
        return "google"
    raise ValueError(f"Invalid GARMIN_MCP_AUTH {raw!r}; expected google or none")


def config_from_env() -> GoogleAuthConfig:
    """Read the Google sign-in settings. Raises ValueError when incomplete."""
    public_url = (os.getenv("GARMIN_MCP_PUBLIC_URL") or "").strip().rstrip("/")
    if not public_url.startswith("https://"):
        raise ValueError("GARMIN_MCP_AUTH=google needs GARMIN_MCP_PUBLIC_URL (https://...)")
    emails = frozenset(
        e.strip().lower()
        for e in (os.getenv("GARMIN_MCP_ALLOWED_EMAILS") or "").split(",")
        if e.strip()
    )
    if not emails:
        raise ValueError("GARMIN_MCP_AUTH=google needs GARMIN_MCP_ALLOWED_EMAILS")
    client_id = (read_secret_env("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    client_secret = (read_secret_env("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    if not client_id or not client_secret:
        raise ValueError(
            "GARMIN_MCP_AUTH=google needs GOOGLE_OAUTH_CLIENT_ID and "
            "GOOGLE_OAUTH_CLIENT_SECRET (or their _FILE variants)"
        )
    redirects = frozenset(
        u.strip()
        for u in (os.getenv("GARMIN_MCP_ALLOWED_REDIRECT_URIS") or "").split(",")
        if u.strip()
    ) or frozenset(DEFAULT_REDIRECT_URIS)
    for uri in redirects:
        if not uri.startswith("https://"):
            raise ValueError(f"GARMIN_MCP_ALLOWED_REDIRECT_URIS entry {uri!r} must be https")
    return GoogleAuthConfig(public_url, emails, client_id, client_secret, redirects)


def auth_settings(config: GoogleAuthConfig) -> AuthSettings:
    return AuthSettings(
        issuer_url=AnyHttpUrl(config.public_url),
        resource_server_url=AnyHttpUrl(config.public_url + "/mcp"),
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[SCOPE],
    )


def _decode_id_token_claims(id_token: str) -> Dict[str, Any]:
    """Claims of an ID token received directly from Google's token endpoint.

    Google's docs allow skipping the signature check for an ID token taken
    straight from its token endpoint over TLS (as here); the issuer, audience
    and expiry are still checked by the caller.
    """
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError) as e:
        raise ValueError("Malformed ID token from Google") from e


def _default_exchange(config: GoogleAuthConfig, code: str) -> Dict[str, Any]:
    try:
        resp = requests.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": config.client_id,
                "client_secret": config.client_secret,
                "redirect_uri": config.callback_url,
                "grant_type": "authorization_code",
            },
            timeout=15,
        )
    except requests.RequestException as e:
        raise ValueError("Could not reach Google to finish sign-in; try again") from e
    if resp.status_code != 200:
        raise ValueError(f"Google token exchange failed ({resp.status_code})")
    return resp.json()


class GoogleOAuthProvider:
    """OAuthAuthorizationServerProvider that delegates sign-in to Google.

    The async methods run store calls on a worker thread, since the Firestore
    client blocks. complete_google_sign_in is synchronous and is itself run
    on a worker thread by the callback route.
    """

    def __init__(
        self,
        config: GoogleAuthConfig,
        store,
        exchange: Optional[Callable[[GoogleAuthConfig, str], Dict[str, Any]]] = None,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.store = store
        self._exchange = exchange or _default_exchange
        self._now = clock

    async def _run(self, fn, *args):
        return await anyio.to_thread.run_sync(fn, *args)

    def _allowed_subject(self, subject: Optional[str]) -> bool:
        return bool(subject) and subject.lower() in self.config.allowed_emails

    def _check_redirects(self, uris) -> bool:
        return all(str(u) in self.config.allowed_redirect_uris for u in uris or [])

    # --- clients -------------------------------------------------------------
    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        doc = await self._run(self.store.get, C_CLIENTS, client_id)
        return OAuthClientInformationFull.model_validate(doc) if doc else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.redirect_uris or not self._check_redirects(client_info.redirect_uris):
            raise RegistrationError(
                "invalid_redirect_uri",
                "This server only accepts clients whose redirect URIs are on its allowlist",
            )
        await self._run(
            self.store.put, C_CLIENTS, client_info.client_id,
            client_info.model_dump(mode="json"),
        )

    # --- authorization -------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self._check_redirects([params.redirect_uri]):
            raise AuthorizeError("unauthorized_client", "redirect URI is not on the allowlist")
        state = secrets.token_urlsafe(32)
        expires = self._now() + PENDING_TTL
        await self._run(
            self.store.put,
            C_PENDING,
            _hash(state),
            {
                "client_id": client.client_id,
                "params": params.model_dump(mode="json"),
                "expires_at": expires,
                "delete_after": _ttl_at(expires),
            },
        )
        query = {
            "client_id": self.config.client_id,
            "redirect_uri": self.config.callback_url,
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "prompt": "select_account",
        }
        return GOOGLE_AUTH_URL + "?" + urlencode(query)

    def complete_google_sign_in(self, state: str, google_code: str) -> str:
        """Handle Google's redirect. Returns the client redirect URL.

        Raises PermissionError when the Google account is not allowed and
        ValueError when the request is invalid or expired.
        """
        pending = self.store.pop(C_PENDING, _hash(state or ""))
        if not pending or pending["expires_at"] < self._now():
            raise ValueError("Sign-in request expired or unknown; start again from your client")
        tokens = self._exchange(self.config, google_code)
        claims = _decode_id_token_claims(tokens.get("id_token", ""))
        if claims.get("iss") not in _GOOGLE_ISSUERS or claims.get("aud") != self.config.client_id:
            raise ValueError("ID token was not issued for this server")
        if float(claims.get("exp", 0)) < self._now():
            raise ValueError("ID token expired")
        email = str(claims.get("email", "")).lower()
        if not claims.get("email_verified") or not self._allowed_subject(email):
            raise PermissionError("This Google account is not allowed to use this server")

        params = AuthorizationParams.model_validate(pending["params"])
        if not self._check_redirects([params.redirect_uri]):
            raise ValueError("redirect URI is not on the allowlist")
        code = secrets.token_urlsafe(32)
        expires = self._now() + CODE_TTL
        auth_code = AuthorizationCode(
            code=code,
            scopes=params.scopes or [SCOPE],
            expires_at=expires,
            client_id=pending["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=email,
        )
        doc = auth_code.model_dump(mode="json", exclude={"code"})
        doc["delete_after"] = _ttl_at(expires)
        self.store.put(C_CODES, _hash(code), doc)
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[AuthorizationCode]:
        doc = await self._run(self.store.get, C_CODES, _hash(authorization_code))
        if not doc:
            return None
        doc = {k: v for k, v in doc.items() if k != "delete_after"}
        code = AuthorizationCode.model_validate({**doc, "code": authorization_code})
        if (
            code.client_id != client.client_id
            or code.expires_at < self._now()
            or not self._allowed_subject(code.subject)
        ):
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if not await self._run(self.store.pop, C_CODES, _hash(authorization_code.code)):
            raise TokenError("invalid_grant", "authorization code already used")
        return await self._run(
            self._issue, client.client_id, authorization_code.scopes,
            authorization_code.subject, authorization_code.resource,
        )

    # --- tokens --------------------------------------------------------------
    def _issue(self, client_id: str, scopes: List[str], subject: Optional[str],
               resource: Optional[str]) -> OAuthToken:
        now = int(self._now())
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        base = {"client_id": client_id, "scopes": scopes, "subject": subject, "resource": resource}
        self.store.put(C_ACCESS, _hash(access), {
            **base, "expires_at": now + ACCESS_TTL, "delete_after": _ttl_at(now + ACCESS_TTL),
        })
        self.store.put(C_REFRESH, _hash(refresh), {
            **base, "expires_at": now + REFRESH_TTL, "delete_after": _ttl_at(now + REFRESH_TTL),
            "access_hash": _hash(access),
        })
        return OAuthToken(
            access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
            scope=" ".join(scopes), refresh_token=refresh,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[RefreshToken]:
        doc = await self._run(self.store.get, C_REFRESH, _hash(refresh_token))
        if (
            not doc
            or doc["client_id"] != client.client_id
            or doc["expires_at"] < self._now()
            or not self._allowed_subject(doc.get("subject"))
        ):
            return None
        return RefreshToken(
            token=refresh_token, client_id=doc["client_id"], scopes=doc["scopes"],
            expires_at=doc["expires_at"], subject=doc.get("subject"),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: List[str]
    ) -> OAuthToken:
        doc = await self._run(self.store.pop, C_REFRESH, _hash(refresh_token.token))
        if not doc:
            raise TokenError("invalid_grant", "refresh token already used")
        if doc.get("access_hash"):
            await self._run(self.store.delete, C_ACCESS, doc["access_hash"])
        return await self._run(
            self._issue, client.client_id, scopes or refresh_token.scopes,
            refresh_token.subject, doc.get("resource"),
        )

    async def load_access_token(self, token: str) -> Optional[AccessToken]:
        doc = await self._run(self.store.get, C_ACCESS, _hash(token))
        if (
            not doc
            or doc["expires_at"] < self._now()
            or not self._allowed_subject(doc.get("subject"))
        ):
            return None
        return AccessToken(
            token=token, client_id=doc["client_id"], scopes=doc["scopes"],
            expires_at=doc["expires_at"], resource=doc.get("resource"),
            subject=doc.get("subject"),
        )

    async def revoke_token(self, token) -> None:
        key = _hash(token.token)
        await self._run(self.store.delete, C_ACCESS, key)
        refresh = await self._run(self.store.pop, C_REFRESH, key)
        if refresh and refresh.get("access_hash"):
            await self._run(self.store.delete, C_ACCESS, refresh["access_hash"])


def install_callback_route(fastmcp, provider: GoogleOAuthProvider) -> None:
    """Add GET /oauth/google/callback, where Google sends the person back."""
    import html

    import anyio
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, RedirectResponse

    @fastmcp.custom_route(CALLBACK_PATH, methods=["GET"])
    async def google_callback(request: "Request"):
        if request.query_params.get("error"):
            return HTMLResponse("Google sign-in was cancelled.", status_code=400)
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        try:
            target = await anyio.to_thread.run_sync(
                provider.complete_google_sign_in, state, code
            )
        except PermissionError:
            return HTMLResponse("This Google account is not allowed here.", status_code=403)
        except ValueError as e:
            return HTMLResponse(f"Sign-in failed: {html.escape(str(e))}", status_code=400)
        return RedirectResponse(target, status_code=302)
