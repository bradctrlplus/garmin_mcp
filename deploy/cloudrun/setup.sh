#!/usr/bin/env bash
# Set up and deploy garmin-mcp on Cloud Run. Run in Google Cloud Shell from
# the repository root, signed in as the project owner. Each stage is safe to
# run again.
#
#   PROJECT=my-project ALLOWED_EMAILS=me@gmail.com deploy/cloudrun/setup.sh infra
#   deploy/cloudrun/setup.sh garmin-login     # you type your Garmin password and code
#   deploy/cloudrun/setup.sh deploy
#   deploy/cloudrun/setup.sh sync-job         # nightly Garmin copy + its schedule
#   deploy/cloudrun/setup.sh sync-now [days]  # run the copy once (e.g. 90 to backfill)
#   deploy/cloudrun/setup.sh status
#
# Between infra and deploy, create the Google OAuth client (see README.md) and
# add its ID and secret as versions of the google-oauth-client-id and
# google-oauth-client-secret secrets.
set -euo pipefail
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
cd "$(dirname "$0")/../.."   # repository root

PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${REGION:-us-east1}"
SERVICE="${SERVICE:-garmin-mcp}"
TZ_NAME="${GARMIN_TZ:-America/New_York}"
JOB="${JOB:-garmin-mcp-sync}"
SCHEDULE_NAME="${SCHEDULE_NAME:-garmin-mcp-nightly}"
SYNC_SCHEDULE="${SYNC_SCHEDULE:-30 23 * * *}"   # 11:30 PM in TZ_NAME
SA_NAME="garmin-mcp-run"
SA="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
SECRETS=(google-oauth-client-id google-oauth-client-secret garmin-tokens-seed)

[ -n "$PROJECT" ] || { echo "Set PROJECT"; exit 1; }
gcloud config set project "$PROJECT" >/dev/null

project_number() { gcloud projects describe "$PROJECT" --format='value(projectNumber)'; }
public_url() { echo "https://${SERVICE}-$(project_number).${REGION}.run.app"; }

infra() {
  gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
    artifactregistry.googleapis.com secretmanager.googleapis.com firestore.googleapis.com \
    cloudscheduler.googleapis.com

  local db_type
  db_type="$(gcloud firestore databases describe --database='(default)' --format='value(type)' 2>/dev/null || true)"
  if [ -z "$db_type" ]; then
    gcloud firestore databases create --database='(default)' --location="$REGION" --type=firestore-native
  elif [ "$db_type" != "FIRESTORE_NATIVE" ]; then
    echo "The (default) database is $db_type, not Firestore Native mode"; exit 1
  fi
  for c in pending codes access refresh; do
    gcloud firestore fields ttls update delete_after \
      --collection-group="garmin_mcp_oauth_${c}" --enable-ttl --async </dev/null \
      || echo "WARNING: could not set the TTL policy on garmin_mcp_oauth_${c}"
  done

  if ! gcloud artifacts repositories describe cloud-run-source-deploy --location="$REGION" >/dev/null 2>&1; then
    gcloud artifacts repositories create cloud-run-source-deploy \
      --repository-format=docker --location="$REGION" --description="Cloud Run source deploys"
  fi

  if ! gcloud iam service-accounts describe "$SA" >/dev/null 2>&1; then
    gcloud iam service-accounts create "$SA_NAME" --display-name="garmin-mcp Cloud Run"
  fi
  gcloud projects add-iam-policy-binding "$PROJECT" \
    --member="serviceAccount:$SA" --role=roles/datastore.user --condition=None >/dev/null

  for s in "${SECRETS[@]}"; do
    gcloud secrets describe "$s" >/dev/null 2>&1 || gcloud secrets create "$s" --replication-policy=automatic
    gcloud secrets add-iam-policy-binding "$s" \
      --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor >/dev/null
  done

  echo
  echo "Service URL will be:      $(public_url)"
  echo "OAuth redirect URI:       $(public_url)/oauth/google/callback"
}

garmin_login() {
  local dir="$HOME/.garmin-mcp-login" tools="$HOME/.garmin-mcp-tools"
  mkdir -p "$dir" && chmod 700 "$dir"
  # garmin-mcp-auth writes the tokens and a base64 copy; keep both in $dir
  # and remove them however this function ends.
  trap 'rm -rf "$HOME/.garmin-mcp-login"' EXIT
  export GARMINTOKENS="$dir" GARMINTOKENS_BASE64="$dir/garmin_tokens_base64"
  if [ ! -x "$tools/bin/uv" ]; then
    python3 -m venv "$tools" && "$tools/bin/pip" install --quiet uv==0.11.32
  fi
  "$tools/bin/uv" run --frozen garmin-mcp-auth --token-path "$dir" --force-reauth

  local new_version
  new_version="$(gcloud secrets versions add garmin-tokens-seed \
    --data-file="$dir/garmin_tokens.json" --format='value(name)')"
  # Disable the older seed versions; only the newest is mounted.
  gcloud secrets versions list garmin-tokens-seed --filter=state=enabled --format='value(name)' \
    | while read -r v; do
        [ "${v##*/}" = "${new_version##*/}" ] || gcloud secrets versions disable "${v##*/}" --secret=garmin-tokens-seed >/dev/null
      done
  rm -rf "$dir"
  echo "Garmin tokens saved to Secret Manager (garmin-tokens-seed); local copies removed."

  # A running service reads the seed only when an instance starts: roll it.
  if gcloud run services describe "$SERVICE" --region "$REGION" >/dev/null 2>&1; then
    gcloud run services update "$SERVICE" --region "$REGION" \
      --update-env-vars "GARMIN_TOKENS_SEED_AT=$(date +%s)" >/dev/null
    echo "Service restarted with the new Garmin sign-in."
  fi
}

deploy() {
  for s in "${SECRETS[@]}"; do
    gcloud secrets versions list "$s" --filter=state=enabled --limit=1 --format='value(name)' | grep -q . \
      || { echo "Secret $s has no version yet"; exit 1; }
  done
  [ -n "${ALLOWED_EMAILS:-}" ] || { echo "Set ALLOWED_EMAILS"; exit 1; }
  local url; url="$(public_url)"
  gcloud run deploy "$SERVICE" --source . --region "$REGION" \
    --service-account "$SA" --allow-unauthenticated \
    --min-instances 0 --max-instances 1 --memory 512Mi --cpu 1 --port 8080 \
    --set-env-vars "^|^GARMIN_MCP_TRANSPORT=streamable-http|GARMIN_MCP_STATELESS_HTTP=true|GARMIN_MCP_HOST=0.0.0.0|GARMIN_MCP_PORT=8080|GARMIN_MCP_AUTH=google|GARMIN_MCP_PUBLIC_URL=${url}|GARMIN_MCP_ALLOWED_EMAILS=${ALLOWED_EMAILS}|GARMIN_MCP_STORE=firestore|GARMIN_EVENT_LOG=true|GARMIN_TOKEN_SYNC=store|GARMIN_TOKENS_SEED_FILE=/seed/garmin_tokens.json|GARMIN_TZ=${TZ_NAME}" \
    --set-secrets "GOOGLE_OAUTH_CLIENT_ID=google-oauth-client-id:latest,GOOGLE_OAUTH_CLIENT_SECRET=google-oauth-client-secret:latest,/seed/garmin_tokens.json=garmin-tokens-seed:latest"
  # Keep the nightly copy on the same code as the service.
  if gcloud run jobs describe "$JOB" --region "$REGION" >/dev/null 2>&1; then
    gcloud run jobs update "$JOB" --region "$REGION" --image "$(service_image)" >/dev/null
    echo "Nightly copy job updated to the new image."
  fi
  status
}

# The service's current image, pinned to its digest when Cloud Run reports one.
service_image() {
  local image rev digest
  image="$(gcloud run services describe "$SERVICE" --region "$REGION" \
    --format='value(spec.template.spec.containers[0].image)')"
  rev="$(gcloud run services describe "$SERVICE" --region "$REGION" \
    --format='value(status.latestReadyRevisionName)')"
  digest="$( [ -n "$rev" ] && gcloud run revisions describe "$rev" --region "$REGION" \
    --format='value(status.imageDigest)' 2>/dev/null || true)"
  echo "${digest:-$image}"
}

# The nightly Garmin copy: a Cloud Run job (the service's image, running
# garmin-mcp-sync) started each night by Cloud Scheduler. No model runs in it.
sync_job() {
  local image; image="$(service_image)"
  [ -n "$image" ] || { echo "Deploy the service first (setup.sh deploy)"; exit 1; }
  gcloud run jobs deploy "$JOB" --region "$REGION" --image "$image" \
    --service-account "$SA" --command garmin-mcp-sync \
    --tasks 1 --max-retries 1 --task-timeout 60m --memory 512Mi --cpu 1 \
    --set-env-vars "^|^GARMIN_MCP_STORE=firestore|GARMIN_TOKEN_SYNC=store|GARMIN_TOKENS_SEED_FILE=/seed/garmin_tokens.json|GARMIN_TZ=${TZ_NAME}|GARMIN_SYNC_DAYS=4" \
    --set-secrets "/seed/garmin_tokens.json=garmin-tokens-seed:latest"
  # Let the service account start the job; Cloud Scheduler signs in as it.
  gcloud run jobs add-iam-policy-binding "$JOB" --region "$REGION" \
    --member="serviceAccount:$SA" --role=roles/run.invoker >/dev/null
  local uri="https://run.googleapis.com/v2/projects/${PROJECT}/locations/${REGION}/jobs/${JOB}:run"
  local verb=create
  gcloud scheduler jobs describe "$SCHEDULE_NAME" --location "$REGION" >/dev/null 2>&1 && verb=update
  gcloud scheduler jobs "$verb" http "$SCHEDULE_NAME" --location "$REGION" \
    --schedule "$SYNC_SCHEDULE" --time-zone "$TZ_NAME" \
    --uri "$uri" --http-method POST --oauth-service-account-email "$SA" >/dev/null
  echo "Nightly Garmin copy scheduled: '$SYNC_SCHEDULE' ($TZ_NAME), job $JOB."
}

# Run the copy once now. Optional first argument: how many days back (default 4).
# Longer windows run as 30-day chunks, each well inside the job's time limit.
sync_now() {
  local days="${1:-4}" chunk=30 end start
  [[ "$days" =~ ^[0-9]+$ ]] && [ "$days" -ge 1 ] && [ "$days" -le 366 ] \
    || { echo "days must be 1 to 366"; exit 1; }
  end="$(TZ="$TZ_NAME" date +%F)"
  while [ "$days" -gt 0 ]; do
    local n=$(( days < chunk ? days : chunk ))
    start="$(date -d "$end -$(( n - 1 )) days" +%F)"
    echo "Copying $start to $end..."
    gcloud run jobs execute "$JOB" --region "$REGION" --wait \
      --args="--start,${start},--end,${end}"
    end="$(date -d "$start -1 day" +%F)"
    days=$(( days - n ))
  done
}

status() {
  local url; url="$(public_url)"
  echo "healthz: $(curl -s -o /dev/null -w '%{http_code}' "$url/healthz")"
  echo "readyz:  $(curl -s "$url/readyz")"
  echo "mcp without a token (expect 401): $(curl -s -o /dev/null -w '%{http_code}' -X POST "$url/mcp")"
  echo "Connector URL for Claude: $url/mcp"
}

case "${1:-}" in
  infra) infra ;;
  garmin-login) garmin_login ;;
  deploy) deploy ;;
  sync-job) sync_job ;;
  sync-now) sync_now "${2:-}" ;;
  status) status ;;
  *) echo "usage: $0 infra|garmin-login|deploy|sync-job|sync-now [days]|status"; exit 1 ;;
esac
