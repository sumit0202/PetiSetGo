# Gemini Live API: what was verified, and what still needs credentials

Checked on **2026-12-05** from this repository's development machine.

## Verified from documentation and the installed SDK

| Item | Finding | Source |
|---|---|---|
| Product path | Gemini Live API on Gemini Enterprise Agent Platform (Google Cloud, project-authenticated) | [Live API overview](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/live-api) |
| Native-audio models | `gemini-3.8-live` (GA, recommended); `gemini-live-2.5-flash-native-audio` (GA). Both list native audio, transcription, voice activity detection and tool use | same page |
| Audio formats | Input raw PCM16, 16 kHz, little-endian. Output raw PCM16, 24 kHz, little-endian | same page |
| Protocol | Stateful WSS; the Gen AI SDK tutorial uses `client.aio.live.connect` from a Python backend | [Gen AI SDK tutorial](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/live-api/get-started-sdk) |
| SDK | `google-genai==3.7.0` (released 2026-12-02), pinned in `server/pyproject.toml` and `uv.lock` | PyPI |
| Client construction | `genai.Client(enterprise=True, project=..., location=...)` (`vertexai=True` is the legacy flag) | `google/genai/client.py` |
| Send methods | `send_realtime_input(audio=Blob(mime_type="audio/pcm;rate=16000"))`, `send_realtime_input(text=...)`, `send_realtime_input(audio_stream_end=True)`, `send_tool_response(function_responses=[FunctionResponse(id, name, response)])` | `google/genai/live.py` |
| Server events used | `server_content.model_turn.parts[].inline_data`, `server_content.interrupted`, `server_content.turn_complete`, `server_content.input_transcription`, `server_content.output_transcription`, `tool_call.function_calls`, `tool_call_cancellation.ids`, `usage_metadata`, `go_away` | `google/genai/types.py` (`LiveServerMessage`, `LiveServerContent`) |
| Barge-in | `RealtimeInputConfig(activity_handling=START_OF_ACTIVITY_INTERRUPTS)` with automatic activity detection (the default) | `types.py` |
| Receive loop | `session.receive()` ends after each completed turn, so the transport loops it; a closed socket raises `APIError` | `live.py` |
| Pricing (Standard, non-global, per 1M tokens) | Gemini 3.8 Live: text in $0.75, audio in $3.00, text out $4.50, audio out $12.00. Gemini 2.5 Flash Live API: text in $0.50, audio in $3.00, text out $2.00, audio out $12.00. Audio = 25 tokens/s. Context re-billed every turn; transcription billed as text output | [Pricing](https://cloud.google.com/gemini-enterprise-agent-platform/generative-ai/pricing), encoded in `server/app/pricing.py` |

## Configuration used by the code

| Setting | Default | Where |
|---|---|---|
| `GEMINI_LIVE_MODEL` | `gemini-3.8-live` | `.env` / Cloud Run env |
| `GOOGLE_CLOUD_LOCATION` | `us-central1` | `.env` / Cloud Run env |
| Response modality | `AUDIO` | `gemini_live.build_config` |
| Transcription | input and output on (`LIVE_TRANSCRIPTION=true`) | same |
| Context window compression | sliding window | same |
| Labels | `app=petisetgo`, `session=<session id>` for billing reports | same |

## Not verified here: needs the team's Google Cloud project

This machine has no Application Default Credentials, no `gcloud`, and no paid project. **No live Gemini session was opened.** The exact unverified steps are:

1. Project entitlement for `gemini-3.8-live` in `us-central1` (or the chosen region). The pricing sheet lists it as non-global; confirm the region list on the model page.
2. A real Live session: connect, stream microphone audio, receive native audio, call `lookup_order`, receive the tool result in the same session.
3. Provider barge-in (`interrupted`) while a reply plays, on a real phone with echo cancellation.
4. Whether input transcription arrives before or shortly after the model's `post_receipt` call. The server waits up to `CONSENT_WAIT_MS` (1500 ms) for it; tune if live tests show longer lags.
5. Hinglish transcription quality for number words ("unnees", "teen") on dock audio.
6. Real `usage_metadata` modality breakdown, which drives cost per receipt.

Running `uv run python -m app.live_smoke --project demo-petisetgo` on this machine fails at step 1 with `DefaultCredentialsError: Your default credentials were not found` (report written to `server/live_smoke_report.json`).

## Exact commands once credentials exist

```bash
gcloud auth application-default login
gcloud config set project YOUR_PROJECT
cd server
# 1. Isolated SDK check: connect, tool round trip, native audio back, barge-in
uv run python -m app.live_smoke --project YOUR_PROJECT --barge-in
uv run python -m app.live_smoke --project YOUR_PROJECT --wav ../bench/audio/po1042_hinglish.wav

# 2. Full app with live voice (emulator ledger, real Gemini)
#    .env: GOOGLE_CLOUD_PROJECT=YOUR_PROJECT, FIRESTORE_EMULATOR_HOST=127.0.0.1:8080
uv run python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# open http://localhost:5173, pick "Live Gemini", press Start
```

Record the printed `live_smoke_report.json` (model, location, SDK, date, timings) in `docs/test-report.md` under "Live voice evidence".
