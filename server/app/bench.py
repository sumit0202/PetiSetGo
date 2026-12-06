"""Repeatable receiving benchmark.

16 planned conditions = 4 count scenarios x 2 speech styles (English, Hinglish) x 2 noise levels
(quiet, ordinary dock noise). This module runs the *scripted* arm against the Firestore emulator:
typed utterances through the same session, tools and posting transaction, with a barge-in while the
read-back plays and a retry/duplicate check after posting. Noise cannot be exercised with typed text,
so those rows are written as planned-but-not-run. Live speech trials are recorded separately in
bench/live-trials-template.csv and never mixed into these results.

    uv run python -m app.bench --out ../bench/results
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .config import get_settings
from .identity import Actor
from .receiving import ReceivingService
from .recorder import Recorder
from .scripted import ScriptedTransport
from .seed import demo_orders, seed_site
from .session import VoiceSession
from .store import make_client

BARGE = "<<barge-in>>"


@dataclass
class Scenario:
    sid: str
    name: str
    expected: tuple[int, int]  # delivered, damaged
    scripts: dict[str, list[str]]
    corrected: bool = False


SCENARIOS = [
    Scenario(
        "S1",
        "damage corrected 2->3 during read-back",
        (19, 3),
        {
            "hinglish": [
                "PO one-zero-four-two, tamatar ki delivery.",
                "Unnees crate aaye hain, do damaged hain",
                BARGE + "Ruko, do nahi, teen damaged hain",
                "Haan, ab sahi hai. Receipt post karo.",
            ],
            "english": [
                "PO one zero four two, tomatoes.",
                "Nineteen crates arrived, two damaged",
                BARGE + "Wait, not two, three damaged",
                "Yes, that's right. Post the receipt.",
            ],
        },
        corrected=True,
    ),
    Scenario(
        "S2",
        "short delivery, no damage",
        (17, 0),
        {
            "hinglish": ["PO 1042 aaya hai", "Satrah crate aaye, koi damaged nahi", "Haan sahi hai"],
            "english": ["PO one zero four two", "Seventeen crates arrived, no damage", "Yes, correct"],
        },
    ),
    Scenario(
        "S3",
        "full undamaged delivery",
        (20, 0),
        {
            "hinglish": ["PO ek shunya chaar do", "Bees crate aaye, sab theek hain", "Haan, post karo"],
            "english": ["PO one zero four two", "Twenty crates delivered, nothing damaged", "Yes, post it"],
        },
    ),
    Scenario(
        "S4",
        "delivered corrected 19->18 during read-back",
        (18, 1),
        {
            "hinglish": [
                "PO 1042",
                "Unnees crate aaye, ek damaged",
                BARGE + "Ruko, unnees nahi, atharah aaye",
                "Haan sahi hai",
            ],
            "english": [
                "PO one zero four two",
                "Nineteen crates arrived, one damaged",
                BARGE + "Wait, not nineteen, eighteen arrived",
                "Yes, that's right",
            ],
        },
        corrected=True,
    ),
]
STYLES = ["english", "hinglish"]
NOISE = ["quiet", "dock"]


@dataclass
class Result:
    condition_id: str
    scenario: str
    speech_style: str
    noise: str
    transport: str = "scripted"
    database: str = "emulator"
    status: str = "planned"
    expected: str = ""
    final: str = ""
    correct_first_pass: bool | None = None
    clarification_needed: bool | None = None
    tool_calls: int = 0
    tool_rejections: int = 0
    barge_in_observed: bool | None = None
    receipt_id: str = ""
    case_opened: bool | None = None
    receipts_for_shipment_after_retries: int | None = None
    duplicate_posts: int | None = None
    session_ms: float | None = None
    commit_ms: float | None = None
    notes: str = ""
    extra: dict = field(default_factory=dict)


async def run_condition(
    svc: ReceivingService, recorder: Recorder, settings, scenario: Scenario, style: str
) -> Result:
    site = f"bench-{scenario.sid.lower()}-{style}-{int(time.time() * 1000) % 10_000_000}"
    seed_site(svc.db, site, "Benchmark site (synthetic)", demo_orders()[:1])
    actor = Actor(uid="bench-receiver", role="receiver", site_ids=(site,), display_name="Bench receiver")
    hold = {"on": False, "turns": []}
    messages: list[dict] = []

    async def emit(msg: dict) -> None:
        messages.append(msg)
        if msg["type"] == "turn_complete":
            if hold["on"]:
                hold["turns"].append(msg["turn"])
            else:
                asyncio.ensure_future(session.on_client_playback_done(msg["turn"]))

    async def emit_audio(turn: int, pcm: bytes) -> None:
        return None

    session = VoiceSession(
        service=svc,
        recorder=recorder,
        actor=actor,
        site_id=site,
        mode="scripted",
        language=style,
        settings=settings,
        emit=emit,
        emit_audio=emit_audio,
        model_label="scripted-rehearsal",
    )
    transport = ScriptedTransport(session, pace=200)
    session.transport = transport
    started = time.perf_counter()
    await session.start()
    task = asyncio.create_task(transport.run())

    async def settle() -> None:
        quiet = 0
        deadline = time.perf_counter() + 20
        while time.perf_counter() < deadline:
            await asyncio.sleep(0.02)
            busy = (
                (not transport._inbox.empty())
                or (transport._speaking is not None and not transport._speaking.done())
                or session.lock.locked()
            )
            quiet = 0 if busy else quiet + 1
            if quiet >= 5:
                return
        raise TimeoutError("scripted session did not settle")

    lines = scenario.scripts[style]
    for i, line in enumerate(lines):
        barge = line.startswith(BARGE)
        text = line.removeprefix(BARGE)
        next_is_barge = i + 1 < len(lines) and lines[i + 1].startswith(BARGE)
        hold["on"] = next_is_barge
        await transport.send_text(text)
        await session.on_user_text(text, "text")
        await settle()
        if barge:
            hold["on"] = False
            if hold["turns"]:
                await session.on_client_playback_done(hold["turns"][-1])
                hold["turns"] = []
            await settle()
    session_ms = (time.perf_counter() - started) * 1000

    traces = [m["event"] for m in messages if m["type"] == "trace"]
    tool_results = [e for e in traces if e["kind"] == "tool_result"]
    replies = [m["text"] for m in messages if m["type"] == "transcript" and m["role"] == "model"]
    receipt = session.receipt
    result = Result(
        condition_id="",
        scenario=scenario.sid,
        speech_style=style,
        noise="",
        status="ran",
        expected=f"{scenario.expected[0]}/{scenario.expected[1]}",
        tool_calls=len(tool_results),
        tool_rejections=sum(1 for e in tool_results if not e["ok"]),
        barge_in_observed=any(e["kind"] == "interruption" and e.get("was_audible") for e in traces)
        if scenario.corrected
        else None,
        clarification_needed=any("?" in r and ("ya " in r or " or " in r) for r in replies),
        session_ms=round(session_ms, 1),
    )
    if receipt:
        t = receipt["totals"]
        result.final = f"{t['delivered']}/{t['damaged']} -> {t['available']}/{t['held']}/{t['missing']}"
        result.correct_first_pass = (t["delivered"], t["damaged"]) == scenario.expected
        result.receipt_id = receipt["receipt_id"]
        result.case_opened = bool(receipt.get("case_id"))
        result.commit_ms = next((e.get("commit_ms") for e in traces if e["kind"] == "receipt_posted"), None)
        ref = session.readback["ref"] if session.readback else None
        # Retry checks: same operation replay, then a different operation ID for the same shipment.
        replay = await asyncio.to_thread(
            svc.post_receipt, actor, site, ref, session._operation_id(ref), session.session_id
        )
        try:
            await asyncio.to_thread(
                svc.post_receipt, actor, site, ref, "OP-bench-other-operation", session.session_id
            )
            result.notes += "second operation unexpectedly accepted; "
        except Exception as exc:  # noqa: BLE001
            result.extra["second_operation"] = getattr(exc, "code", type(exc).__name__)
        counts = await asyncio.to_thread(svc.counts, site)
        result.receipts_for_shipment_after_retries = counts["receipts"]
        result.duplicate_posts = counts["receipts"] - 1
        result.extra["replay_same_receipt"] = replay["receipt_id"] == receipt["receipt_id"]
    else:
        result.correct_first_pass = False
        result.notes += "no receipt posted; "
    await transport.close()
    await asyncio.gather(task, return_exceptions=True)
    await session.close()
    return result


async def run_all() -> list[Result]:
    settings = get_settings()
    if not settings.uses_emulator:
        raise SystemExit(
            "The scripted benchmark only runs against the Firestore emulator (set FIRESTORE_EMULATOR_HOST)."
        )
    db = make_client(settings)
    svc = ReceivingService(db, settings.readback_ttl_seconds)
    recorder = Recorder(db)
    results: list[Result] = []
    for scenario in SCENARIOS:
        for style in STYLES:
            ran = await run_condition(svc, recorder, settings, scenario, style)
            for noise in NOISE:
                row = Result(**{**ran.__dict__, "noise": noise, "extra": dict(ran.extra)})
                row.condition_id = f"{scenario.sid}-{style[:2].upper()}-{noise.upper()}"
                if noise == "dock":
                    row = Result(
                        condition_id=row.condition_id,
                        scenario=scenario.sid,
                        speech_style=style,
                        noise=noise,
                        status="planned (needs live audio + noise mix)",
                        expected=row.expected,
                        notes="Typed text cannot exercise acoustic noise; run with bench/live_trial.py and a mixed clip.",
                    )
                results.append(row)
    return results


def write_results(out: Path, results: list[Result]) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    fields = [k for k in Result.__dataclass_fields__ if k != "extra"] + ["extra"]
    with (out / f"scripted-{stamp}.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for r in results:
            writer.writerow(
                {**{k: getattr(r, k) for k in fields if k != "extra"}, "extra": json.dumps(r.extra)}
            )
    ran_rows = [r for r in results if r.status == "ran"]
    summary = {
        "generated_utc": stamp,
        "transport": "scripted (rule-based, typed text)",
        "database": "Firestore emulator",
        "planned_conditions": len(results),
        "conditions_run": len(ran_rows),
        "correct_first_pass": sum(1 for r in ran_rows if r.correct_first_pass),
        "duplicate_posts_in_retry_tests": sum(r.duplicate_posts or 0 for r in ran_rows),
        "barge_ins_observed": sum(1 for r in ran_rows if r.barge_in_observed),
        "barge_ins_planned": sum(1 for r in ran_rows if r.barge_in_observed is not None),
        "note": "Scripted/emulator evidence only. Not live speech, not acoustic noise, not field timing.",
    }
    (out / f"scripted-{stamp}.json").write_text(
        json.dumps({"summary": summary, "rows": [r.__dict__ for r in results]}, indent=2), encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out", default="../bench/results")
    args = parser.parse_args()
    summary = write_results(Path(args.out), asyncio.run(run_all()))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
