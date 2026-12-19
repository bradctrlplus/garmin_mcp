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
survives instance restarts. Tokens are stored only as SHA-256 hashes.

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
| `GARMIN_MCP_ALLOWED_REDIRECT_URIS` | optional; defaults to claude.ai's connector callback |

Only MCP clients whose redirect URIs are on that list can register or sign in,
so a sign-in can never hand its code to a client you didn't choose. Removing
an account from `GARMIN_MCP_ALLOWED_EMAILS` cuts off its tokens on next use.

The Google OAuth client is a "Web application" client whose authorized
redirect URI is `<GARMIN_MCP_PUBLIC_URL>/oauth/google/callback`.

## One-time setup (outline)

1. Create a Firestore database in Native mode in the project, with a TTL
   policy on the `delete_after` field of the `garmin_mcp_oauth_*` collections
   so expired sign-in records are removed.
2. Create a service account for the service with `roles/datastore.user` and
   `roles/secretmanager.secretAccessor` on the secrets it reads.
3. Create the Google OAuth client and store its ID and secret in Secret Manager.
4. Store the Garmin login tokens made by `garmin-mcp-auth` in Secret Manager
   and mount them at the `GARMINTOKENS` path.
5. Deploy from source (Cloud Build builds this Dockerfile into Artifact
   Registry), with `--max-instances=1` and `--min-instances=0` to stay in the
   free tier, and `--allow-unauthenticated` so MCP clients can reach the OAuth
   endpoints; every MCP request still needs a token from step 3's sign-in.
6. In claude.ai, add a custom connector with the URL `<public URL>/mcp`.

`/healthz` and `/readyz` stay open for probes; they reveal only "up" and
"logged in".
