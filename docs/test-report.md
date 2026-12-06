# Test report

Run on 2026-12-05 on Windows 11 (build 26200), Python 3.12.10, Node 24.22.3, Firebase CLI 15.37.0 with Cloud Firestore Emulator 1.22.0 on Temurin JRE 21.0.13. All data synthetic.

**Headline:** the ledger, session, consent gate, browser rehearsal and benchmark were exercised and pass. **No live Gemini session was run**: this machine has no Google Cloud credentials. Live-audio items are marked *not run* below, and no live figure appears anywhere in this repository.

## Commands and observed results

| Check | Command | Result |
|---|---|---|
| Server tests, fresh emulator | `firebase emulators:exec --only firestore --project demo-petisetgo "cd server && uv run python -m pytest -q"` (what `npm run test:server` runs; alternate ports via `--config` because a dev emulator was already running) | **72 passed** in 34.5 s (before the last two tests were added) |
| Server tests, final | `cd server && FIRESTORE_EMULATOR_HOST=127.0.0.1:8080 uv run python -m pytest -q` | **74 passed** in 34.4 s |
| Concurrency repeat | concurrency tests ×8 | **0 failures in 8 runs** (16 executions), 5–44 s per run while the emulator resolved contention |
| Server lint and format | `uv run ruff check app tests ../bench` / `ruff format --check` | All checks passed / formatted |
| Web typecheck | `cd web && npx tsc -b` | no errors |
| Web lint | `npx eslint .` | no findings |
| Web unit tests | `npx vitest run` | **13 passed** (3 files) |
| Web build | `npx vite build` | built: 261.5 kB JS (81.4 kB gzip), 5.8 kB CSS |
| Scripted benchmark | `uv run python -m app.bench --out ../bench/results` | 16 planned, 8 run (quiet), **8/8 correct**, **0 duplicate posts**, 4/4 barge-ins observed |
| Trial driver protocol | `python bench/live_trial.py --mode scripted ...` | posted R-1042-Q8FQ, 19/3 → 16/3/1 |
| Noise mixer | synthetic clips at 5 dB target | measured 5.00 dB SNR |
| Live smoke | `uv run python -m app.live_smoke --project demo-petisetgo` | **not run past auth**: `DefaultCredentialsError: Your default credentials were not found` |
| Docker image | `docker build .` | **not run**: Docker is not installed on this machine |
| Cloud Run deploy | — | **not run** (left to the team) |

Server test files: `test_domain.py` (36, pure logic), `test_receipts.py` (21, ledger against the emulator), `test_session.py` (10, scripted transport + session + emulator), `test_api.py` (7, FastAPI + WebSocket + emulator).

## Required checks

Evidence types: **DB** = emulator-backed automated test that verifies Firestore state; **Session** = automated scripted-session test; **Browser** = manual run in a real Chromium-based browser against localhost (scripted mode); **Live** = real Gemini audio.

| Required check | DB | Session / API | Browser | Live |
|---|---|---|---|---|
| Happy path with changed counts, exactly one posting, both stock balances, one linked case, real receipt ID | `test_happy_path_with_correction_posts_exactly_once` (16/3 stock, counts 1/1/2/1/1) | `test_demo_conversation_with_barge_in`, `test_websocket_demo_flow_and_supervisor_view` | R-1042-MGTX and R-1042-K2C6, stock 16/3, supervisor saw the same ID | not run |
| Short delivery, no damage | `test_short_delivery_without_damage` | bench S2 | — | not run |
| Full undamaged delivery has no case | `test_full_undamaged_delivery_has_no_case` | bench S3 | — | not run |
| 2→3 damaged while the read-back plays; "do nahi, teen" | — | `test_demo_conversation_with_barge_in`, bench S1 | trace: playback stopped 1.1 s into the read-back, CF-M8BFNB invalidated, revision 2 | not run |
| Correction to delivered only | `test_correction_to_delivered_only_keeps_damage` | bench S4 | — | not run |
| Old confirmation reference rejected | `test_happy_path…` (superseded), `test_posting_requires…` | `test_demo…` (stale ref), `test_close_correction_and_confirmation…` | — | not run |
| Correction after a completed confirmation uses the adjustment path | `test_correction_after_posting_uses_adjustment_path` | `test_correction_after_posting_goes_to_supervisor` | — | not run |
| Silence | — | `test_model_request_alone_is_not_consent` (no user turn → `no_affirmative_turn`) | — | not run |
| "nahin" | — | `test_nahin_blocks_posting_and_keeps_draft` | — | not run |
| Mixed unit / unclear count | `test_unit_mismatch_needs_clarification_then_review` | `test_unit_clarification` ("3 damaged crate, ya 3 kg?") | — | not run |
| Duplicate confirmation | `test_replay_returns_original_receipt` | `test_demo…` (second post → same ID, `idempotent_replay`) | — | not run |
| Over-delivery | `test_over_delivery_goes_to_review_and_cannot_post` | `test_over_delivery_needs_supervisor` | — | not run |
| Excessive damage | `test_excess_damage_rejected_without_new_revision` | — | — | not run |
| Unknown or already-posted order | `test_unknown_and_already_posted_orders` | `test_websocket_demo_flow…` (second receiver hears "pehle hi receive") | — | not run |
| Unconfirmed drafts leave stock untouched | asserted (0/0) in several tests | asserted in session tests | — | — |
| Concurrent commits from two sessions | `test_concurrent_commits_from_two_sessions_post_once`, `test_five_concurrent_sessions_never_double_post` | — | — | — |
| Dropped response after commit | `test_dropped_response_after_commit_then_retry` | API replay of `/receipts/commit` returns the same receipt | — | — |
| Failed transaction halfway | `test_failed_transaction_halfway_leaves_nothing` (all counts 0, stock 0, read-back still usable) | — | — | — |
| Receiver attempting supervisor actions | `test_supervisor_case_workflow_and_role_checks` | `test_identity_and_role_boundaries` (HTTP 403) | — | — |
| Supervisor resolving a case | same (release, write-off, reason required, resolve) | — | case actions visible on the Supervisor screen | — |
| Cross-site read or write denied | `test_cross_site_reads_and_writes_denied` | HTTP 403 + WebSocket `wrong_site` | — | — |
| Local demo users cannot sign in to the hosted app | — | `test_hosted_mode_rejects_local_identities` (header, query, and IAP email of a local user all rejected; IAP verifier mocked) | — | real IAP not run |
| Microphone denial | — | `capture.test.ts` (NotAllowedError → "denied" with type-instead hint; insecure context; no device) | — | not run on a phone |
| Muted audio | — | — | mute indicator and "Test speaker" exist; not exercised | not run |
| Missing credentials | — | `test_live_mode_without_credentials_fails_visibly` (visible error, session `failed`, cost "unavailable") | — | live smoke fails at auth, as expected |
| WebSocket loss mid-draft | — | `test_reconnect_mid_draft_resumes_and_requires_fresh_readback` | — | not run |
| Real-time playback interruption | — | `audio.test.ts` (queue stops, late chunks dropped, cut turn never reported played) | synthetic tones stopped mid-read-back; trace shows `playback_stopped` | not run |
| Persistent read-back of posted results | trace and receipt read back from Firestore | `test_websocket_demo_flow…` (trace endpoint) | Trace screen after page reload shows the saved session | — |
| Second receiver in a fresh browser | — | `test_websocket_demo_flow…` (u-dev session) | — | — |
| Lint, build, automated tests | ruff | pytest 74 | tsc, eslint, vitest 13, vite build | — |
| Live audio smoke test | — | — | — | **not run (no credentials)** |

## Scripted timings observed in the browser (not live)

From the Evidence tab after the second browser run (localhost, scripted mode, emulator): reply latency median 97 ms (n=3; typed text → first synthetic tone scheduled), confirmation → receipt on screen 65 ms (n=1), server commit 30 ms (n=1), tool latency median 13 ms (n=5). These describe the rehearsal path only and say nothing about Gemini latency.

## Defects found by testing and fixed

1. **Windows clock resolution.** `time.monotonic()` on Python 3.12/Windows ticks every ~15.6 ms, so a confirmation in the same tick as read-back completion looked "earlier" and was rejected. Consent now uses a sequence mark taken at completion, and timing uses `perf_counter`.
2. **Echo guard too broad.** The 250 ms post-playback guard also dropped typed confirmations; it now applies only to speech transcripts.
3. **Trace keyword collision.** `_trace("metric", kind=...)` would have raised on the first client latency metric and closed the voice socket. Fixed, with a WebSocket test.
4. **Session status race.** The provider error reached the browser before the session was recorded as failed. Failure is now persisted first, and `close()` is idempotent.
5. **Concurrent-post livelock.** Two posts for one shipment sometimes both exhausted the client's 5 transaction attempts (`ValueError: Failed to commit transaction in 5 attempts`). No duplicate, but no receipt either. Now: 20 attempts, a retryable `ledger_busy` code, and session retries with the same operation ID. Five-session stress test added.
6. **End-of-speech detector under steady noise.** Constant noise louder than the initial floor kept the detector in "speaking" forever. Added a calibration window and slow floor rise; tests cover dock noise.
7. **Browser findings:** captions duplicated typed lines; leaving the Receive tab left the WebSocket open (session stuck "active"); the default identity was the supervisor; every tab announced `aria-current`. All fixed.

## Known limits

- **Live Gemini path unverified**: project entitlement, real native-audio round trip, provider barge-in on a phone, transcription timing relative to `post_receipt`, Hinglish number recognition on dock audio, and the real usage breakdown. See `docs/live-api-verification.md`.
- **Microphone capture never ran in a browser.** Scripted mode does not open the microphone, and Live mode was not run. Capture, echo cancellation and local barge-in by voice are untested on hardware; only their error handling is unit-tested.
- **Consent detection is a keyword classifier** over the transcript (Hinglish, English, Devanagari). Unusual phrasings fall through to "ask again". It is deliberately strict.
- **Over-delivery and unit-mismatch reviews** can only be closed by a supervisor (the draft is closed and recounted). Supervisor-approved posting of an over-delivery is not built.
- **One item and one shipment per order**, by design for this prototype.
- **Hosted identity** was tested with a mocked IAP verifier; real IAP and Cloud Run were not exercised. The Docker image was not built here.
- **Emulator contention behaviour** differs from production Firestore; repeat the concurrency tests against a disposable hosted database before a pilot.
- **Cost summary** scans all session documents; fine at prototype volume only.
- **Scripted rehearsal** understands the demo phrasing and common variants, not general speech.
- Push-to-talk keeps automatic voice activity detection on and sends `audio_stream_end` on release, rather than manual activity signals.
