# Running on Google Cloud Run

This fork adds three things for a private deployment on Cloud Run:

- **Google sign-in in front of the server** (`GARMIN_MCP_AUTH=google`). The
  server acts as its own OAuth authorization server for MCP clients such as
  claude.ai custom connectors, and only issues a token after the person signs
  in with a Google account listed in `GARMIN_MCP_ALLOWED_EMAILS`.
- **A personal health log** (`GARMIN_EVENT_LOG=true`): events the user tells
  the assistant about (food, drinks, caffeine, medicine, sleep, symptoms,
  injuries, surroundings, blood draws) and measurements (lab results,
  temperatures, daily severity scores), kept next to their Garmin data. See
  "Health log" below.
- **A nightly Garmin copy** (`garmin-mcp-sync`): a Cloud Run job that copies
  the user's Garmin data into Firestore each night, so analysis reads one
  database instead of asking Garmin day by day. See "Nightly Garmin copy".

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
6. `deploy/cloudrun/setup.sh sync-job` creates the nightly Garmin copy job and
   its schedule (run `infra` again first if it was set up before this job
   existed, to enable Cloud Scheduler). `deploy/cloudrun/setup.sh sync-now 90`
   copies the last 90 days once, in 30-day runs.

`/healthz` and `/readyz` stay open for probes; they reveal only "up" and
"logged in".

## Health log

Tools (registered with `GARMIN_EVENT_LOG=true`):

| Tool | What it does |
| --- | --- |
| `event_kinds` | The kinds of events, their detail fields, the follow-up questions to ask, and what belongs in Garmin instead (weight, missed workouts, water, blood pressure) |
| `log_event` | Saves an event: kind, start, optional end, time zone, precision, the user's words, structured details, status, links |
| `update_event` | Changes an event (for example closes a symptom episode); refused if it changed since it was read; keeps an edit history |
| `list_events` / `list_open_events` | Events that overlap some dates (spans on every day they touch, open episodes up to now) / open episodes and pending lab draws |
| `log_measurement` / `list_measurements` | One value at one moment, such as a lab result linked to its draw, with the value as printed, units and the lab's range |
| `delete_event` / `delete_measurement` | Deletes one record and its history |

- **Versions.** Events saved before schema version 2 (type, at, note,
  duration) are read as they are; nothing is rewritten.
- **Retries.** Each save may carry a `client_key`; saving again with the
  same key returns the saved record. A save also warns when an event of the
  same kind is within 10 minutes.
- **Time.** A time without an offset is read in the zone of an open travel
  event (an open `environment` event with `details.tz`), else `GARMIN_TZ`.
  Wall times that don't exist or happen twice on a clock-change day are
  refused. A date alone is saved with precision `day`.
- **Lab results.** A blood draw is a `lab_draw` event, pending until its
  results are saved as measurements linked to it; the report PDF stays in the
  user's own Google Drive and the event keeps only its Drive file id and name.
- **Privacy.** Notes, details and values are never printed or logged, error
  messages name the field and not the value, the MCP library's request logging
  (DEBUG) is kept off, and these records never carry the `delete_after` field
  that the sign-in collections use for automatic deletion. Tests check all of
  this. Keep real entries out of this public repository's issues and PRs.

## Nightly Garmin copy

`garmin-mcp-sync` copies today and the 3 days before (Garmin fills in late
data) into Firestore: one `garmin_days` document per date with the main numbers
(sleep, HRV, resting heart rate, stress, Body Battery, steps, SpO2,
respiration, training readiness, hydration), Garmin's full answer per date and
item in `garmin_raw`, and one document per activity, weigh-in and blood
pressure reading. Each run is recorded in `garmin_sync_runs`. It uses the same
stored Garmin tokens as the service and saves refreshed ones back every
minute. It stops early if Garmin rejects the sign-in or rate-limits it; a
single item that fails is recorded in the run and doesn't fail the job, so
Cloud Run retries only runs that couldn't start or copied nothing. It prints
only counts and item names. No model runs in it.

The read tools `list_garmin_days`, `list_garmin_activities`,
`list_garmin_weigh_ins`, `get_garmin_copy_raw` and `garmin_copy_status` read
only this copy.

`setup.sh sync-job` deploys it as the Cloud Run job `garmin-mcp-sync` with
the service's image and schedules it with Cloud Scheduler at 11:30 PM in
`GARMIN_TZ` (`SYNC_SCHEDULE` changes that). `setup.sh deploy` keeps the job on
the service's newest image.

Expected cost is about $0 a month: a run is about 50 Garmin calls a second
apart, a minute or two of one vCPU (the Cloud Run jobs free tier is 240,000
vCPU-seconds a month), one Cloud Scheduler job (3 are free per billing
account), about 100 Firestore writes a night (20,000 a day are free) and a
few MB of storage a year (1 GiB is free).

If a Garmin refresh happens in the job while a service instance is also up,
both save their tokens; the newer save wins. The schedule runs late at night
to keep this rare. If the service later can't sign in, run `garmin-login`.
