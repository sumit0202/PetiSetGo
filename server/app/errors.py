from __future__ import annotations

from typing import Any

HTTP_STATUS = {
    "unauthenticated": 401,
    "forbidden": 403,
    "wrong_site": 403,
    "not_found": 404,
    "order_not_found": 404,
    "receipt_not_found": 404,
    "case_not_found": 404,
    "readback_not_found": 404,
    "draft_not_found": 404,
}


class DomainError(Exception):
    """A business-rule rejection. `code` is stable and is returned to Gemini as a tool result."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    @property
    def http_status(self) -> int:
        return HTTP_STATUS.get(self.code, 409)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "message": self.message, **self.details}
