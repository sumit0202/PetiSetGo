"""Dated, configurable Live API rate table. Costs computed here are estimates from reported token usage."""

from __future__ import annotations

import json
from pathlib import Path

DEFAULT_RATES: dict = {
    "source": "https://cloud.google.com/gemini-enterprise-agent-platform/generative-ai/pricing",
    "retrieved": "2026-12-05",
    "currency": "USD",
    "per_tokens": 1_000_000,
    "notes": [
        "Standard tier, non-global endpoint, <=200K input tokens.",
        "Live API bills every token in the session context window on each turn, so re-processed context is included in "
        "reported prompt tokens.",
        "Transcription text is billed at the text output rate.",
        "Audio converts at 25 tokens per second.",
        "The gemini-live-2.5-flash-native-audio rates use the sheet's 'Gemini 2.5 Flash Live API' row; confirm the SKU mapping.",
    ],
    "models": {
        "gemini-3.8-live": {
            "input": {"TEXT": 0.75, "AUDIO": 3.00, "IMAGE": 1.00, "VIDEO": 1.00},
            "output": {"TEXT": 4.50, "AUDIO": 12.00},
        },
        "gemini-live-2.5-flash-native-audio": {
            "input": {"TEXT": 0.50, "AUDIO": 3.00, "IMAGE": 3.00, "VIDEO": 3.00},
            "output": {"TEXT": 2.00, "AUDIO": 12.00},
        },
    },
}


def load_rates(pricing_file: str | None) -> dict:
    if pricing_file:
        return json.loads(Path(pricing_file).read_text(encoding="utf-8"))
    return DEFAULT_RATES


def usage_cost(usage: dict, model: str, rates: dict) -> dict:
    """usage = {"input": {"AUDIO": n, ...}, "output": {...}} -> {"usd": float|None, "missing": [...]}.

    Returns usd=None when any token bucket has no published rate, so the UI shows "unavailable"
    instead of a partial number.
    """
    table = rates.get("models", {}).get(model)
    if table is None:
        return {"usd": None, "missing": [f"no rate for model {model}"]}
    total = 0.0
    missing: list[str] = []
    per = rates.get("per_tokens", 1_000_000)
    for direction in ("input", "output"):
        for modality, tokens in usage.get(direction, {}).items():
            if not tokens:
                continue
            rate = table.get(direction, {}).get(modality)
            if rate is None:
                missing.append(f"{direction}:{modality}")
                continue
            total += tokens * rate / per
    return {"usd": None if missing else round(total, 6), "missing": missing}
