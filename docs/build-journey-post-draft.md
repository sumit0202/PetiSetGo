# Draft build-journey post (for team review, not posted)

> Fill in the bracketed parts only with results you actually measured. Delete any line you cannot back with evidence.

---

**At a produce dock, the count changes while you are still saying it.**

"Unnees crate aaye hain, do damaged... ruko, teen damaged."

For #BuildwithGemini, team Suvi-The Unbeatable (led by Sumit Ahuja) built **PetiSetGo** on Track 2, Voice-Driven Agentic Workflow Automation. A receiver reports a delivery in Hinglish, interrupts the assistant mid-read-back to fix a number, hears the corrected totals, and confirms one inventory receipt. The supervisor gets one linked case for the missing and damaged crates.

What we focused on:
- **Native audio both ways with Gemini Live on Google Cloud.** Gemini interprets "do nahi, teen" in context and calls typed business tools. The server owns the arithmetic, units, stock and receipt IDs.
- **A read-back is only confirmable if it finished playing.** If the worker interrupts, the old confirmation expires. The model asking to post is never taken as consent; the server checks for a later "haan" from the worker.
- **One transaction per receipt.** Receipt, stock movements and the discrepancy case are saved together in Firestore. Retries and two phones posting at once still give one receipt (we test this against the Firestore emulator).

What we measured: [live median reply latency: n = __, median __ ms] · [confirmation to receipt on screen: __ ms] · [cost per posted receipt: $__ (estimate)]. Our engineering target is a sub-second median reply; anything not yet measured says so.

What's next: 20 matched receipts at one dock, manual vs voice, then one question to the operations manager: is the time saved worth paying for a second month?

Thanks @Google Cloud @YourStory @Hack2skill. #BuildwithGemini

[Attach: the 90-second demo video, recorded as one continuous take]
