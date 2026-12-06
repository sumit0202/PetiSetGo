# Benchmark plan, pilot plan and unit economics

## Engineering targets (targets, not results)

| Target | Observed so far |
|---|---|
| Median reply latency under 1 s (live) | **Not measured**: no live session has run |
| Zero duplicate posts in retry tests | 0 duplicates in 8 scripted conditions plus all emulator retry and concurrency tests |
| At least 90% correct first-pass counts (live speech) | **Not measured** for speech. Scripted text: 8 of 8 (rule-based stand-in, not Gemini) |

## The 16 planned conditions

`bench/conditions.csv` lists 4 count scenarios × 2 speech styles × 2 noise levels:

| Scenario | Spoken path | Expected result |
|---|---|---|
| S1 | 19 delivered, 2 damaged, corrected to 3 during the read-back | 16 available, 3 held, 1 missing, case |
| S2 | 17 delivered, no damage | 17 / 0 / 3 missing, case |
| S3 | 20 delivered, no damage | 20 / 0 / 0, no case |
| S4 | 19 delivered corrected to 18 during the read-back, 1 damaged | 17 / 1 / 2 missing, case |

Speech styles: English and Hinglish. Noise: quiet, and ordinary dock noise mixed at a fixed SNR with `bench/mix_noise.py` (record noise file, offset and SNR per trial).

### Scripted arm (runs without credentials)

```bash
npm run bench:scripted        # starts the emulator, runs, writes bench/results/scripted-<UTC>.csv/.json
```

Last run (2026-12-05, `bench/results/scripted-20261205T150035Z.*`): 8 quiet conditions ran, 8 of 8 final tuples correct, 4 of 4 planned barge-ins observed, 0 duplicate posts after a same-operation replay plus a second operation ID per condition. The 8 dock-noise rows are marked "planned (needs live audio + noise mix)". These are **scripted/emulator** results.

### Live speech arm (needs credentials, volunteers and consent)

1. Get written consent before recording any volunteer; note the form reference in `bench/live-trials-template.csv`. Use speaker codes, not names.
2. Record each utterance as 16 kHz mono WAV (or speak live). Make the dock-noise version with `python bench/mix_noise.py clean.wav noise.wav mixed.wav --snr 5 --offset 12`.
3. Run a trial through the app (server with credentials running):
   ```bash
   python bench/live_trial.py --mode live --user u-rina --steps po.wav counts.wav "!correction.wav" yes.wav --out bench/results/T01.local.json
   ```
   `!` marks the clip sent about 1.5 s into the next read-back (barge-in). Or run the same script live on a phone.
4. Fill one row per trial in the template: final tuple, whether a human clarification was needed, tool rejections, retries, receipt ID, timings from the Evidence tab.
5. Vary speakers and repeat as time permits. Keep failed and timed-out sessions in the sheet.

`bench/audio/` and `*.local.*` results are git-ignored so raw recordings are not committed by accident.

## Paired manual vs voice timing

- **Manual** tab: same order, Start timer → type counts → Review → Post. Records `e2e_receiving` in mode `manual` with a trial ID.
- **Voice**: Start → speak → receipt on screen. Records `e2e_receiving` in mode `live`.
- Same start (button press) and finish (receipt ID rendered). Alternate which comes first per pair (`order_first` column in `bench/pilot-results-sheet.csv`).
- Time saved = median of (manual − voice) over completed pairs. A retried voice receipt counts once.

Export raw, anonymized timings from Evidence → "Export raw timings" (speaker IDs are hashed).

## Field pilot proposal (separate from the 16 conditions)

- One dock, 20 matched receipts (`bench/pilot-results-sheet.csv`, P01–P20, alternating order).
- Measure: seconds per receipt manual vs voice, errors caught by the read-back, supervisor cases opened, retries, support requests.
- Ask the operations manager one question at the end: do the measured savings justify paying for a second month?
- Keep these field numbers apart from bench results.

## International pilot

Start with a US produce wholesaler at one dock with English receipt exports (Supervisor → Export receipts CSV). Keep the worker's read-back in their spoken language. The workflow is comparable to a GS1 receiving advice ([GS1 logistics interoperability model](https://ref.gs1.org/standards/logistics-interoperability/)); PetiSetGo is **not** GS1-certified and does **not** integrate with a customer's warehouse system.

## Unit economics

### Cost per posted receipt (measured when live sessions exist)

Evidence tab → "Cost per posted receipt": the sum of token cost across **all** live sessions (including failed ones and retries, with re-processed context and transcription as reported in `usage_metadata`) ÷ unique posted receipts. Rates come from the dated table in `server/app/pricing.py` (retrieved 2026-12-05). Hosting and database costs are entered from the billing report. Any missing usage or price shows "unavailable". Every figure is an estimate.

### Pilot calculator (editable on the Evidence tab)

Illustrative US distributor assumptions, all hypotheses:

| Input | Value |
|---|---|
| Receipts per site per month | 500 |
| Minutes saved per receipt | 2 |
| Loaded labor | USD 18 / hour |
| Subscription | USD 99 / site / month |
| Variable delivery cost | USD 0.04 / receipt |
| Fixed infrastructure | USD 15 / site / month |

- Labor capacity released = 500 × 2 ÷ 60 × 18 = **USD 300**
- Buyer value after subscription = 300 − 99 = **USD 201**
- Provider contribution = 99 − 0.04 × 500 − 15 = **USD 64** before support, sales and taxes

A paid pilot must validate timing, support load, price acceptance and actual usage cost. The USD 40 prototype cloud budget is a planning ceiling enforced only by the app's usage stop.
