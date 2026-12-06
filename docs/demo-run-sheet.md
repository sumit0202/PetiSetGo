# 90-second demo run sheet

Record one continuous take for the correction and confirmation (12–60 s). Use the **Live Gemini** mode. If live access is not ready on the day, record the same flow in **Scripted rehearsal** and say so on screen: the mode banner already reads "SCRIPTED REHEARSAL · rule-based stand-in, synthetic tones, not AI audio". Never present a rehearsal as live audio.

## Before recording

- [ ] Server running with credentials (`GOOGLE_CLOUD_PROJECT` set, ADC or Cloud Run). Run `uv run python -m app.live_smoke --barge-in` once and keep the report.
- [ ] Reset the demo data (Supervisor → "Reset demo data" in the emulator, or `npm run reset`). Stock shows 0 available / 0 held.
- [ ] Phone on HTTPS (Cloud Run URL, or a local HTTPS option from the README), volume up, headset if the room echoes.
- [ ] Second window logged in as the supervisor, on the Supervisor tab.
- [ ] Screen recorder on the phone and the laptop.

## Script

| Time | On screen | Said |
|---|---|---|
| 0–12 s | Receive tab: PO-1042 not yet identified. Supervisor window: stock 0 / 0. | **Sumit:** "This is a receiver at a produce dock. PO-1042 expects 20 crates of tomatoes. Today the count is shouted, written down and typed again later, and corrections get lost." |
| 12–40 s | Press **Start** (Live Gemini). Captions and phase indicator update. | **Receiver:** "PO one-zero-four-two, tamatar ki delivery." Gemini names the order and 20 crates. **Receiver:** "Unnees crate aaye hain, do damaged hain." While Gemini is reading back: **"Ruko, do nahi, teen damaged hain."** Audio stops immediately; Damaged changes to 3; the revision number goes up. |
| 40–60 s | Tiles: 16 Available, 3 Held for inspection, 1 Missing. Confirm button appears after the read-back. | Gemini reads 16 available, 3 held, 1 missing. **Receiver:** "Haan, ab sahi hai. Receipt post karo." The receipt card shows the real ID (e.g. R-1042-XXXX) and the case ID. Scroll to "Measured timings" to show the actual reply latency and confirmation-to-receipt time. |
| 60–76 s | Supervisor window → Refresh: one case for that receipt, separate shortage and damage reasons, bilingual summary, stock 16 / 3. Then reload the phone page (or replay the commit). | **Sumit:** "The supervisor gets one linked case. If the network drops and the phone retries, the stock stays 16 available and 3 held, and there is still one receipt." |
| 76–90 s | Evidence tab: live timings (n, median), cost per posted receipt or "unavailable", pilot calculator. | **Sumit:** "The buyer is the warehouse or receiving manager running a site. The first thing a one-site pilot must prove is time saved per receipt on 20 matched receipts. The savings and price on screen are assumptions until that pilot measures them." |

## If something goes wrong

- Provider error banner → press **Reconnect**; the draft resumes and Gemini reads the totals again before posting.
- Microphone denied → use the "Type instead of speaking" box and the **Confirm** button; say on camera that the voice step was skipped.
- Do not cut between the correction and the confirmation; re-record the whole 12–60 s segment instead.
