"""Typed business tools exposed to Gemini, and the session system instruction."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

LANGUAGES = {
    "hinglish": "Hinglish: Hindi words in Roman script mixed with English, the way the worker speaks",
    "english": "simple, clear English",
    "hindi": "simple spoken Hindi",
}


class _Args(BaseModel):
    model_config = ConfigDict(extra="ignore")


class LookupOrderArgs(_Args):
    po: str | None = Field(
        default=None, description="PO number or digits as spoken, e.g. '1042' or 'PO-1042'"
    )
    item: str | None = Field(default=None, description="Item as spoken, e.g. 'tamatar' or 'tomatoes'")


class SetDraftCountsArgs(_Args):
    po: str
    expected_revision: int = Field(ge=0)
    delivered: int | None = Field(default=None, ge=0)
    damaged: int | None = Field(default=None, ge=0)
    unit: str | None = None
    unit_confirmed_by_worker: bool = False


class PrepareReadbackArgs(_Args):
    po: str | None = None


class PostReceiptArgs(_Args):
    confirmation_ref: str


class GetReceiptArgs(_Args):
    po: str | None = None
    receipt_id: str | None = None


class RequestAdjustmentArgs(_Args):
    receipt_id: str
    delivered: int | None = Field(default=None, ge=0)
    damaged: int | None = Field(default=None, ge=0)
    note: str = ""


ARG_MODELS: dict[str, type[_Args]] = {
    "lookup_order": LookupOrderArgs,
    "set_draft_counts": SetDraftCountsArgs,
    "prepare_readback": PrepareReadbackArgs,
    "post_receipt": PostReceiptArgs,
    "get_receipt": GetReceiptArgs,
    "request_supervisor_adjustment": RequestAdjustmentArgs,
}

# OpenAPI-subset schemas accepted by FunctionDeclaration.parameters.
TOOL_SCHEMAS: list[dict] = [
    {
        "name": "lookup_order",
        "description": (
            "Read-only. Find the purchase order at this site by PO digits and/or item. Returns the item, unit, "
            "expected quantity and receiving status. If status is 'ambiguous', ask the worker to choose one PO."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "po": {"type": "STRING", "description": "PO number or digits as spoken, e.g. '1042'"},
                "item": {"type": "STRING", "description": "Item as spoken, e.g. 'tamatar' or 'tomatoes'"},
            },
        },
    },
    {
        "name": "set_draft_counts",
        "description": (
            "Patch the receiving draft. Include ONLY the fields the worker just stated or corrected; omitted fields keep "
            "their value. Pass expected_revision from the last draft you saw (0 for a new order). Returns the new "
            "revision and server-computed totals, or a rejection code you must act on (for example unit_mismatch "
            "means ask which unit; damage_exceeds_delivery means ask again)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "po": {"type": "STRING", "description": "The identified PO, e.g. 'PO-1042'"},
                "expected_revision": {"type": "INTEGER", "description": "Draft revision you are changing"},
                "delivered": {
                    "type": "INTEGER",
                    "description": "Units physically delivered, including damaged ones",
                },
                "damaged": {"type": "INTEGER", "description": "Delivered units that are damaged"},
                "unit": {
                    "type": "STRING",
                    "description": "Unit the worker used, only if they said one, e.g. 'crate' or 'kilo'",
                },
                "unit_confirmed_by_worker": {
                    "type": "BOOLEAN",
                    "description": "True only if the worker insisted on a unit that differs from the order unit after you asked",
                },
            },
            "required": ["po", "expected_revision"],
        },
    },
    {
        "name": "prepare_readback",
        "description": (
            "Call when delivered and damaged are both known. Returns the exact totals and a confirmation_ref for the "
            "current revision. Immediately speak the returned 'say' line in the worker's language, then wait."
        ),
        "parameters": {"type": "OBJECT", "properties": {"po": {"type": "STRING"}}},
    },
    {
        "name": "post_receipt",
        "description": (
            "Post the receipt. Call only after you finished speaking the read-back and the worker clearly agreed in a "
            "later turn. The server independently verifies the read-back finished playing and that the worker said yes; "
            "if it rejects, follow the returned message."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "confirmation_ref": {
                    "type": "STRING",
                    "description": "confirmation_ref from prepare_readback",
                }
            },
            "required": ["confirmation_ref"],
        },
    },
    {
        "name": "get_receipt",
        "description": "Read the saved receipt and linked supervisor case. Use after a reconnect or timeout before posting again.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"po": {"type": "STRING"}, "receipt_id": {"type": "STRING"}},
        },
    },
    {
        "name": "request_supervisor_adjustment",
        "description": (
            "Use when the worker corrects a quantity AFTER the receipt was posted. Records the request on the supervisor "
            "case; stock does not change until a supervisor records an adjustment."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "receipt_id": {"type": "STRING"},
                "delivered": {"type": "INTEGER"},
                "damaged": {"type": "INTEGER"},
                "note": {"type": "STRING"},
            },
            "required": ["receipt_id"],
        },
    },
]


def system_instruction(
    site_name: str, receiver_name: str, language: str, resume_note: str | None = None
) -> str:
    lang = LANGUAGES.get(language, LANGUAGES["hinglish"])
    lines = [
        f"You are PetiSetGo, a voice assistant for a produce receiver on a noisy unloading dock at {site_name}.",
        f"The receiver is {receiver_name}. Speak {lang}. Keep each reply to one or two short sentences.",
        "",
        "Workflow:",
        "1. Identify the delivery with lookup_order using the PO digits and/or item the worker said. Say the PO and expected quantity.",
        "2. Record counts with set_draft_counts. Send only the fields the worker stated or corrected. Interpret corrections in "
        "context: 'do nahi, teen damaged' changes damaged from 2 to 3 and leaves delivered unchanged; 'unnees nahi, atharah aaye' "
        "changes only delivered.",
        "3. If the order, unit or a number is unclear, ask exactly one specific question (for example 'Teen damaged crates, ya "
        "teen kilos?') and wait. Never guess and never state a confidence score.",
        "4. When delivered and damaged are both known, call prepare_readback and speak its 'say' line with the exact numbers. Then stop.",
        "5. Only after the worker clearly agrees in a later turn, call post_receipt with the confirmation_ref. If they change "
        "anything, call set_draft_counts again and read back again. If a tool rejects, follow its message.",
        "6. After post_receipt returns ok, say the receipt ID exactly as returned and that a supervisor will review any difference.",
        "",
        "Rules: never compute available, held or missing yourself; use tool results. Never say a receipt is saved unless "
        "post_receipt returned ok. After a reconnect or timeout call get_receipt before posting again. After posting, a "
        "quantity correction needs request_supervisor_adjustment.",
    ]
    if resume_note:
        lines += ["", f"Session context: {resume_note}"]
    return "\n".join(lines)
