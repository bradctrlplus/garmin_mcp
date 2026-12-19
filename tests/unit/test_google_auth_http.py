"""The OAuth layer is wired into the HTTP app: metadata is served, /mcp needs a token."""

from starlette.testclient import TestClient
from mcp.server.fastmcp import FastMCP

from garmin_mcp import google_auth
from garmin_mcp.kvstore import MemoryStore

PUBLIC = "https://garmin.example.run.app"


def _app():
    config = google_auth.GoogleAuthConfig(PUBLIC, frozenset({"me@example.com"}), "cid", "secret")
    provider = google_auth.GoogleOAuthProvider(config, MemoryStore())
    fastmcp = FastMCP(
        "test", auth=google_auth.auth_settings(config), auth_server_provider=provider
    )
    google_auth.install_callback_route(fastmcp, provider)
    return fastmcp.streamable_http_app()


def test_metadata_and_protection():
    with TestClient(_app()) as client:
        meta = client.get("/.well-known/oauth-authorization-server").json()
        assert meta["issuer"].rstrip("/") == PUBLIC
        assert meta["registration_endpoint"] == PUBLIC + "/register"

        resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert resp.status_code == 401
        assert "resource_metadata" in resp.headers.get("www-authenticate", "")


def test_callback_rejects_unknown_state():
    with TestClient(_app()) as client:
        resp = client.get("/oauth/google/callback?state=nope&code=x", follow_redirects=False)
        assert resp.status_code == 400
        resp = client.get("/oauth/google/callback?error=access_denied")
        assert resp.status_code == 400


def test_registration_only_accepts_allowlisted_redirects():
    with TestClient(_app()) as client:
        bad = client.post("/register", json={"redirect_uris": ["https://evil.example/cb"],
                                              "token_endpoint_auth_method": "none"})
        assert bad.status_code == 400
        good = client.post("/register", json={
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "token_endpoint_auth_method": "none"})
        assert good.status_code == 201
