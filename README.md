# PetiSetGo

Voice receiving for produce warehouses. **Build with Gemini · Track 2: Voice-Driven Agentic Workflow Automation** · Team **Suvi-The Unbeatable**, led by **Sumit Ahuja**.

A receiver on a noisy dock says *"PO one-zero-four-two, tamatar ki delivery… unnees crate aaye hain, do damaged hain"*, interrupts the read-back with *"ruko, do nahi, teen damaged hain"*, hears **16 available, 3 held for inspection, 1 missing**, says *"haan, ab sahi hai"*, and one receipt is posted. The supervisor sees one linked case for the shortage and the damage.

- **Live Gemini**: native audio in and out through a server WebSocket to the Gemini Live API on Google Cloud (`gemini-3.8-live`, `google-genai` 3.7.0), with typed business tools.
- **Scripted rehearsal**: a clearly labelled, rule-based stand-in with synthetic tones that drives the same session, tools and ledger. It needs no API key and never counts as live audio.
- **Ledger**: Firestore (emulator locally). One transaction writes the receipt, stock movements, the discrepancy case and the idempotency record.

| Receiving phone | Supervisor queue |
|---|---|
| ![Posted receipt](docs/img/petisetgo-03-posted.png) | ![Supervisor case](docs/img/petisetgo-05-supervisor.png) |

Screenshots are from a scripted rehearsal against the emulator (2026-12-05).

## Run a rehearsal locally (no paid key)

Prerequisites: Node 22.12+ (or 20.19+), Python 3.12, [uv](https://docs.astral.sh/uv/), Java 21+ (for the Firestore emulator).

```bash
cp .env.example .env
npm install                    # Firebase CLI for the Firestore emulator
(cd web && npm install)
(cd server && uv sync)

npm run emulator               # terminal 1: Firestore emulator on 127.0.0.1:8080 (project demo-petisetgo)
npm run seed                   # once: Sabzi Depot, users, PO-1042 (20 crates), PO-1047, stock at zero
npm run api                    # terminal 2: FastAPI on http://127.0.0.1:8000
npm run web                    # terminal 3: http://localhost:5173
```

Open http://localhost:5173. The yellow **LOCAL DEMO IDENTITY · emulator only** selector picks a synthetic user (Rina is the receiver, Arjun the supervisor). On **Receive**, keep **Scripted rehearsal**, press **Start**, and tap the four script lines. Tap the third while the read-back is still playing to interrupt it.

Reset the demo site: `npm run reset` (refuses unless it is talking to the emulator), or **Reset demo data** in the header as the supervisor.

## Start the real voice experience

```bash
gcloud auth application-default login
# in .env: GOOGLE_CLOUD_PROJECT=<your project>   GEMINI_LIVE_MODEL=gemini-3.8-live   GOOGLE_CLOUD_LOCATION=us-central1
npm run emulator               # ledger stays on the emulator
npm run api
npm run web                    # http://localhost:5173 → Receive → Live Gemini → Start
```

Check the provider first: `cd server && uv run python -m app.live_smoke --project <your project> --barge-in` writes `live_smoke_report.json` with model, region, SDK version, timings and whether `lookup_order` and `interrupted` were observed. See [docs/live-api-verification.md](docs/live-api-verification.md) for what is and isn't verified.

### On a real phone (HTTPS needed for the microphone)

- **Local TLS**: `mkcert -install && mkcert <laptop-ip> localhost`, install mkcert's root CA on the phone, then build the web app and serve everything from FastAPI:
  ```bash
  (cd web && npm run build)
  cd server && STATIC_DIR=../web/dist uv run python -m uvicorn app.main:app --host 0.0.0.0 --port 8443 \
      --ssl-certfile ../<laptop-ip>+1.pem --ssl-keyfile ../<laptop-ip>+1-key.pem
  ```
  Open `https://<laptop-ip>:8443`. Local identity mode lets anyone on the network pick a demo user, so use a trusted network only.
- **Hosted**: deploy to Cloud Run behind IAP ([docs/deploy-cloud-run.md](docs/deploy-cloud-run.md)).

## Tests and checks

```bash
npm run test:server                                   # starts/stops the emulator, runs 74 server tests
cd server && uv run ruff check app tests              # lint
cd web && npm run typecheck && npm run lint && npm test && npm run build
npm run bench:scripted                                # 16-condition plan, scripted arm → bench/results/
```

With an emulator already running: `cd server && FIRESTORE_EMULATOR_HOST=127.0.0.1:8080 uv run python -m pytest -q`.

Observed results, the required-checks matrix and known limits: [docs/test-report.md](docs/test-report.md).

## How it works

- [docs/architecture.md](docs/architecture.md): data-flow diagram, read-back and consent state machine, Firestore schema, posting transaction, role boundaries.
- Business tools given to Gemini: `lookup_order` (read-only), `set_draft_counts` (explicit field patch + expected revision), `prepare_readback` (short-lived confirmation reference), `post_receipt` (eligible reference + a later affirmative user turn + stable operation ID), `get_receipt`, and `request_supervisor_adjustment` for corrections after posting.
- The server owns units, arithmetic (`available = delivered − damaged`, `held = damaged`, `missing = expected − delivered`), roles, stock changes and receipt IDs.

## Repository map

```
server/app/      FastAPI app, session, Gemini Live transport, scripted transport, ledger, seed, bench, live smoke
server/tests/    domain, emulator ledger, session (barge-in, consent), API + WebSocket tests
web/src/         React + TypeScript client: audio capture/playback, voice hook, five screens
bench/           16 planned conditions, noise mixer, live trial driver, blank trial and pilot sheets, results
docs/            architecture, live API verification, deployment, benchmark and pilot plan, test report,
                 demo run sheet, draft build-journey post, screenshots
Dockerfile       single Cloud Run image (built web app served by FastAPI)
```

## Configuration

All settings are in [.env.example](.env.example). Credentials never go in `.env` or the browser; the server uses Application Default Credentials locally and the Cloud Run service account when hosted.

## Data

Everything is synthetic: Sabzi Depot, Mandi Two, the suppliers and the users are fictional. Microphone audio is streamed, not stored.
