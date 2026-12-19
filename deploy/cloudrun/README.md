# Running on Google Cloud Run

This fork adds two things for a private deployment on Cloud Run:

- **Google sign-in in front of the server** (`GARMIN_MCP_AUTH=google`). The
  server acts as its own OAuth authorization server for MCP clients such as
  claude.ai custom connectors, and only issues a token after the person signs
  in with a Google account listed in `GARMIN_MCP_ALLOWED_EMAILS`.
- **A personal event log** (`GARMIN_EVENT_LOG=true`): `log_event`,
  `list_events` and `delete_event` tools that keep the user's own events
  (coffee, meals, naps...) next to their Garmin data.

Both keep their state in Firestore (`GARMIN_MCP_STORE=firestore`) so it
survives instance restarts. OAuth tokens are stored only as SHA-256 hashes;
the Garmin login tokens are stored as they are (see below).

## Settings

| Variable | Value |
| --- | --- |
| `GARMIN_MCP_TRANSPORT` | `streamable-http` |
| `GARMIN_MCP_STATELESS_HTTP` | `true` |
| `GARMIN_MCP_HOST` | `0.0.0.0` |
| `GARMIN_MCP_PORT` | `8080` (Cloud Run's port) |
| `GARMIN_MCP_AUTH` | `google` |
| `GARMIN_MCP_PUBLIC_URL` | the service's `https://...run.app` URL |
| `GARMIN_MCP_ALLOWED_EMAILS` | the Google account(s) allowed in |
| `GOOGLE_OAUTH_CLIENT_ID_FILE` / `GOOGLE_OAUTH_CLIENT_SECRET_FILE` | Secret Manager mounts |
| `GARMIN_MCP_STORE` | `firestore` |
| `GARMIN_EVENT_LOG` | `true` |
| `GARMIN_TZ` | the user's IANA time zone, e.g. `America/New_York` |
| `GARMIN_TOKEN_SYNC` | `store` |
| `GARMIN_TOKENS_SEED_FILE` | `/seed/garmin_tokens.json` (Secret Manager mount) |
| `GARMIN_MCP_ALLOWED_REDIRECT_URIS` | optional; defaults to claude.ai's connector callback |

Only MCP clients whose redirect URIs are on that list can register or sign in,
so a sign-in can never hand its code to a client you didn't choose. Removing
an account from `GARMIN_MCP_ALLOWED_EMAILS` cuts off its tokens on next use.

The Google OAuth client is a "Web application" client whose authorized
redirect URI is `<GARMIN_MCP_PUBLIC_URL>/oauth/google/callback`.

## Garmin login tokens

Cloud Run has no lasting disk, so `GARMIN_TOKEN_SYNC=store` keeps the Garmin
tokens in Firestore and saves them again whenever garminconnect refreshes
them. `GARMIN_TOKENS_SEED_FILE` (the `garmin-tokens-seed` secret) seeds them
the first time and whenever you sign in to Garmin again. A new seed takes
effect when an instance starts; `setup.sh garmin-login` restarts the service
for you. Anyone with Firestore access in the project can read these tokens,
so keep the project to yourself.

## One-time setup

Run these in Google Cloud Shell from a clone of this repository.

1. `PROJECT=<project-id> deploy/cloudrun/setup.sh infra` enables the APIs and
   creates the Firestore database (with TTL policies on `delete_after`), the
   Artifact Registry repository, the `garmin-mcp-run` service account and
   three empty secrets. It prints the service URL and the OAuth redirect URI.
2. In the console, under Google Auth Platform: set up branding (External,
   Testing, with your account as a test user), then create a "Web application"
   client with the printed redirect URI. Add its ID and secret as versions of
   `google-oauth-client-id` and `google-oauth-client-secret`.
3. `deploy/cloudrun/setup.sh garmin-login` asks for your Garmin email,
   password and MFA code, stores the tokens in `garmin-tokens-seed` and deletes
   the local copy.
4. `ALLOWED_EMAILS=<you@gmail.com> deploy/cloudrun/setup.sh deploy` builds
   this Dockerfile with Cloud Build and deploys it with one instance at most.
   It ends by printing `status`: `/healthz`, `/readyz` and a 401 from `/mcp`.
5. In claude.ai, add a custom connector with the printed `/mcp` URL.

`/healthz` and `/readyz` stay open for probes; they reveal only "up" and
"logged in".
