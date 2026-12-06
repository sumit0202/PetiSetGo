# PetiSetGo architecture

## Data flow

```mermaid
flowchart LR
  subgraph Phone["Receiver's phone (browser)"]
    MIC["Mic, AudioWorklet\n16 kHz PCM16, echo cancellation"]
    VAD["Energy end-of-speech detector\n(timing + local barge-in only)"]
    PLAY["Playback queue\n24 kHz PCM16, per-turn cancel"]
    UI["Receive / Trace / Supervisor / Evidence"]
  end
  subgraph Run["Cloud Run: FastAPI (one service)"]
    WS["/ws/voice\nsession per socket"]
    SES["VoiceSession\nrevision, turn, read-back state,\nconsent gate"]
    LT["GeminiLiveTransport\n(google-genai 3.7.0)"]
    ST["ScriptedTransport\n(rule-based rehearsal)"]
    SVC["ReceivingService\nvalidation, arithmetic, transactions"]
    REST["REST API\nroles + site scope"]
  end
  GEM["Gemini Live API on Google Cloud\ngemini-3.8-live, native audio,\nfunction calling, transcription"]
  FS[("Firestore\n(emulator locally)")]

  MIC -- "binary PCM frames" --> WS
  WS -- "binary: turn id + PCM" --> PLAY
  PLAY -- "playback_done / playback_stopped" --> WS
  VAD -. "metrics, barge-in" .-> WS
  WS --> SES
  SES <--> LT
  SES <--> ST
  LT <-- "audio both ways, tool calls,\ninterrupted, turn_complete" --> GEM
  SES -- "typed tool calls" --> SVC
  SVC -- "one transaction per post" --> FS
  UI <--> REST --> SVC
  SES -- "ordered trace events,\nmetrics, usage" --> FS
```

Credentials never reach the browser. The server reaches Gemini with Application Default Credentials locally or the Cloud Run service account when hosted. The browser holds no Firestore credentials; `firestore.rules` denies all client access.

## Who owns what

| Concern | Owner |
|---|---|
| Understanding Hinglish, choosing tools, asking one clarifying question, speaking the read-back | Gemini (live) or the scripted rule set (rehearsal) |
| Units, arithmetic (`available = delivered - damaged`, `held = damaged`, `missing = expected - delivered`), validation | `domain.py` on the server |
| Draft revisions, read-back references, consent evidence, receipt IDs, stock changes | `receiving.py` (Firestore transactions) |
| Whether a read-back finished playing, and whether a later user turn agreed to it | `session.py`, using browser playback acknowledgements and transcripts |

## Read-back and consent state machine

```mermaid
stateDiagram-v2
  [*] --> pending_playback: prepare_readback (new ref, bound to receiver, site, session, revision)
  pending_playback --> playing: first model audio after the tool response
  playing --> completed: turn_complete received AND browser reports playback_done for that turn
  pending_playback --> interrupted: provider interrupted / browser stopped playback
  playing --> interrupted: provider interrupted / browser stopped playback
  pending_playback --> superseded: set_draft_counts changes the revision / new read-back / reconnect
  playing --> superseded
  completed --> superseded
  completed --> consumed: consent recorded + post_receipt transaction commits
  completed --> expired: TTL (default 120 s)
```

`post_receipt` succeeds only when all of these hold inside the session and the transaction:

1. The reference is the session's current read-back and its status is `completed`.
2. A user turn recorded after completion (typed text, or a speech transcript that arrived more than 250 ms after playback ended) classifies as affirmative on the server (`domain.classify_consent`): an affirmative marker, no negation or correction marker, and no number that is not in the read-back. Silence, "nahin" and "haan, chaar damaged" are rejected. Tapping **Confirm** after a completed read-back is the accessible alternative.
3. In the Firestore transaction: the operation ID is new (or an identical replay), the shipment has no receipt key yet, the draft revision still equals the read-back revision, the order is still receivable, and consent was recorded after completion.

The model asking to post is never treated as consent on its own.

## Firestore schema

All business data lives under `sites/{siteId}` so every query is site-scoped.

| Path | Purpose | Key fields |
|---|---|---|
| `users/{uid}` | Role and site assignment | `role` (receiver, supervisor), `site_ids`, `email`, `local_only` |
| `sites/{site}` | Site | `name`, `disposable` (reset allowed), `synthetic` |
| `sites/{site}/orders/{po}` | Purchase order, one shipment | `po_digits`, `sku`, `unit`, `expected_qty`, `shipment_id`, `status` (open, received), `receipt_id` |
| `sites/{site}/stock/{sku}` | Physical stock balances | `available`, `held`, `written_off`, `version` |
| `sites/{site}/drafts/{draftId}` | Versioned draft per session and PO | `delivered`, `damaged`, `revision`, `status` (open, needs_review, posted, closed), `history[]`, `active_readback`, `receiver_uid`, `session_id` |
| `sites/{site}/readbacks/{ref}` | Short-lived confirmation reference | `revision`, `status`, `turn`, `completed_at`, `consent_at`, `consent_source`, `expires_at`, `totals` |
| `sites/{site}/receipts/{receiptId}` | Posted receipt (immutable quantities) | totals, `operation_id`, `confirmation_ref`, `case_id`, `effective` (after adjustments), `adjustments[]` |
| `sites/{site}/receipt_keys/{shipmentId}` | Unique site+shipment key, created with `create()` | `receipt_id` |
| `sites/{site}/operations/{operationId}` | Idempotency record | `payload_hash`, `actor`, `result` |
| `sites/{site}/movements/{id}` | Stock ledger lines | `bucket` (available, held), `qty`, `kind` (receipt, release, write_off, adjustment), `reason`, `by` |
| `sites/{site}/cases/{caseId}` | Discrepancy or pre-post review case | `kind`, `reasons[]` (shortage, damage, over_delivery, unit_mismatch), `held_remaining`, `summary_en`, `summary_hi`, `supplier_claim`, `adjustment_requests[]`, `history[]` |
| `sites/{site}/audit/{id}` | Audit events | `actor`, `role`, `action`, references |
| `sites/{site}/sessions/{sid}` (+ `events/{seq}`) | Session record and ordered trace | `mode`, `model`, `status`, `usage`, `receipts[]` |
| `sites/{site}/metrics/{id}` | Timings | `mode`, `kind`, `value_ms`, `outcome`, `method` |
| `config/usage` | Usage stop | `live_paused` |

## The posting transaction

`ReceivingService.post_receipt` reads the operation, read-back, draft, order, receipt key and stock, then in the same transaction writes: the receipt, the receipt key (`create`, so a second shipment post fails), the stock balance, one movement per non-zero bucket, a case when anything is missing or damaged, the order and draft status, the consumed read-back, the operation result, and an audit event. Firestore retries the function on contention; the second of two concurrent posts sees the receipt key and returns `already_posted`.

Failure injection points (`post_after_writes`, `post_after_commit`) exist for tests only.

## Role boundaries (server-enforced)

| Action | Receiver | Supervisor | Other site |
|---|---|---|---|
| Lookup orders, draft counts, read back, post a confirmed receipt | yes | no | denied (`wrong_site`) |
| Request an adjustment after posting | yes | no | denied |
| View cases, audit | no | yes | denied |
| Acknowledge, release held, write off, record adjustment, resolve (reason required) | no | yes | denied |
| Pause live sessions (usage stop), reset emulator data | no | yes (reset: emulator only) | denied |

Resolving a case never settles a supplier claim; `supplier_claim` stays `not_settled` and the supervisor records the outcome in words.

## Identity

- **Local (`APP_ENV=local`)**: a visibly marked "LOCAL DEMO IDENTITY · emulator only" selector sends `X-Local-User` (or `?user=` on the WebSocket). Only users with `local_only=true` are accepted, and the server refuses this mode unless `FIRESTORE_EMULATOR_HOST` is set.
- **Hosted (`APP_ENV=hosted`)**: Identity-Aware Proxy in front of Cloud Run. The server verifies `X-Goog-IAP-JWT-Assertion` against `IAP_AUDIENCE`, maps the email to a `users` document, and rejects any request carrying a local identity or mapping to a `local_only` user.

## Privacy

Raw microphone audio is streamed to Gemini and never written to storage. Transcripts appear in the session trace for accessibility and audit. Logs pass through a filter that redacts bearer tokens, API keys and IAP assertions. All orders, people and suppliers are synthetic.
