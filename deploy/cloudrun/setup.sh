#!/usr/bin/env bash
# Set up and deploy garmin-mcp on Cloud Run. Run in Google Cloud Shell from
# the repository root, signed in as the project owner. Each stage is safe to
# run again.
#
#   PROJECT=my-project ALLOWED_EMAILS=me@gmail.com deploy/cloudrun/setup.sh infra
#   deploy/cloudrun/setup.sh garmin-login     # you type your Garmin password and code
#   deploy/cloudrun/setup.sh deploy
#   deploy/cloudrun/setup.sh status
#
# Between infra and deploy, create the Google OAuth client (see README.md) and
# add its ID and secret as versions of the google-oauth-client-id and
# google-oauth-client-secret secrets.
set -euo pipefail
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${REGION:-us-east1}"
SERVICE="${SERVICE:-garmin-mcp}"
TZ_NAME="${GARMIN_TZ:-America/New_York}"
SA_NAME="garmin-mcp-run"
SA="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
SECRETS=(google-oauth-client-id google-oauth-client-secret garmin-tokens-seed)

[ -n "$PROJECT" ] || { echo "Set PROJECT"; exit 1; }
gcloud config set project "$PROJECT" >/dev/null

project_number() { gcloud projects describe "$PROJECT" --format='value(projectNumber)'; }
public_url() { echo "https://${SERVICE}-$(project_number).${REGION}.run.app"; }

infra() {
  gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
    artifactregistry.googleapis.com secretmanager.googleapis.com firestore.googleapis.com

  if ! gcloud firestore databases describe --database='(default)' >/dev/null 2>&1; then
    gcloud firestore databases create --database='(default)' --location="$REGION" --type=firestore-native
  fi
  for c in pending codes access refresh; do
    gcloud firestore fields ttls update delete_after \
      --collection-group="garmin_mcp_oauth_${c}" --enable-ttl --async </dev/null || true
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
  local dir="$HOME/.garmin-mcp-login"
  mkdir -p "$dir" && chmod 700 "$dir"
  command -v uv >/dev/null || pip install --user --quiet uv==0.11.32
  export PATH="$HOME/.local/bin:$PATH"
  uv run --frozen garmin-mcp-auth --token-path "$dir" --force-reauth
  gcloud secrets versions add garmin-tokens-seed --data-file="$dir/garmin_tokens.json" >/dev/null
  rm -rf "$dir"
  echo "Garmin tokens saved to Secret Manager (garmin-tokens-seed); local copy removed."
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
  status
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
  status) status ;;
  *) echo "usage: $0 infra|garmin-login|deploy|status"; exit 1 ;;
esac
