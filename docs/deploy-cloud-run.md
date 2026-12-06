# Deploying to Cloud Run (for the team to run)

Nothing here has been run from this repository: deployment, paid resources and IAP setup are left to the team. Commands use the `gcloud` CLI; check flags against current docs before running, especially IAP for Cloud Run.

## Prerequisites

- A Google Cloud project with billing, and a budget alert (alerts notify; they do not cap spend).
- Entitlement to the Live model in the chosen region (see `docs/live-api-verification.md`).
- `gcloud` CLI, signed in as a project owner or equivalent.
- Firestore in Native mode, one database.
- Google accounts for the receiver and supervisor who will sign in through IAP.

## 1. Enable services and create the database

```bash
export PROJECT=your-project REGION=us-central1
gcloud config set project $PROJECT
gcloud services enable run.googleapis.com aiplatform.googleapis.com firestore.googleapis.com \
  iap.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com
gcloud firestore databases create --location=$REGION
```

## 2. Service account with scoped roles

```bash
gcloud iam service-accounts create petisetgo-run --display-name="PetiSetGo Cloud Run"
SA=petisetgo-run@$PROJECT.iam.gserviceaccount.com
gcloud projects add-iam-policy-binding $PROJECT --member=serviceAccount:$SA --role=roles/aiplatform.user
gcloud projects add-iam-policy-binding $PROJECT --member=serviceAccount:$SA --role=roles/datastore.user
```

No key file is created; Cloud Run uses the attached identity.

## 3. Deploy

```bash
gcloud run deploy petisetgo --source . --region $REGION \
  --service-account $SA --no-allow-unauthenticated \
  --timeout 3600 --session-affinity --min-instances 0 --max-instances 2 \
  --set-env-vars APP_ENV=hosted,GOOGLE_CLOUD_PROJECT=$PROJECT,GOOGLE_CLOUD_LOCATION=$REGION,GEMINI_LIVE_MODEL=gemini-3.8-live,USAGE_STOP_USD=40
```

- `--timeout 3600` keeps voice WebSockets open up to Cloud Run's 60-minute limit.
- The image (see `Dockerfile`) builds the React app and serves it from FastAPI, so one HTTPS origin carries the page, the API and `wss://.../ws/voice`.

## 4. Put Identity-Aware Proxy in front

Enable IAP for the Cloud Run service (console: Security → Identity-Aware Proxy, or the IAP-for-Cloud-Run `gcloud` flags), then grant access:

```bash
gcloud iap web add-iam-policy-binding --resource-type=cloud-run --service=petisetgo --region=$REGION \
  --member=user:receiver@example.com --role=roles/iap.httpsResourceAccessor
```

Copy the IAP audience shown for the service (for Cloud Run IAP it takes the form `/projects/PROJECT_NUMBER/locations/REGION/services/petisetgo`; confirm in the console) and set it:

```bash
gcloud run services update petisetgo --region $REGION --update-env-vars IAP_AUDIENCE=/projects/NUMBER/locations/$REGION/services/petisetgo
```

The server refuses to start in hosted mode without `IAP_AUDIENCE`, verifies every request's `X-Goog-IAP-JWT-Assertion`, and rejects local demo identities.

## 5. Roles and a disposable demo site

Run from your laptop with ADC against the hosted database (no emulator variable set):

```bash
cd server
export APP_ENV=hosted GOOGLE_CLOUD_PROJECT=$PROJECT
uv run python -m app.seed seed --allow-disposable-hosted --site sabzi-depot
uv run python -m app.seed grant --email receiver@example.com --role receiver --site sabzi-depot --name "Dock receiver"
uv run python -m app.seed grant --email supervisor@example.com --role supervisor --site sabzi-depot --name "Supervisor"
# Reset is allowed only because the site document says disposable=true:
uv run python -m app.seed reset --allow-disposable-hosted --site sabzi-depot
```

## 6. Smoke check

1. Open the Cloud Run URL on a phone (HTTPS, so the microphone works). IAP signs you in.
2. Receive tab → Live Gemini → Start → run the demo script.
3. Supervisor account → Supervisor tab → the same receipt ID and one case.
4. Evidence tab → live timings and cost per posted receipt (estimate).

## Costs to watch

- Live API tokens (audio in and out dominate; context is re-billed per turn).
- Cloud Run instance time while WebSockets are open.
- Firestore reads and writes (small at prototype scale).

The app's **usage stop** refuses new live sessions when the token-based estimate reaches `USAGE_STOP_USD` or a supervisor presses "Pause live sessions". It is not a billing cap.
