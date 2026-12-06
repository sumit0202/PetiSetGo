from __future__ import annotations

from dataclasses import dataclass, field

from .errors import DomainError


@dataclass(frozen=True)
class Actor:
    uid: str
    role: str  # "receiver" | "supervisor"
    site_ids: tuple[str, ...]
    display_name: str = ""
    email: str = ""
    local_only: bool = False
    languages: tuple[str, ...] = field(default=("hinglish",))

    def require_site(self, site_id: str) -> None:
        if site_id not in self.site_ids:
            raise DomainError("wrong_site", "This user is not assigned to that site", site_id=site_id)

    def require_role(self, *roles: str) -> None:
        if self.role not in roles:
            raise DomainError("forbidden", f"Requires role: {' or '.join(roles)}", role=self.role)

    @classmethod
    def from_doc(cls, uid: str, doc: dict) -> Actor:
        return cls(
            uid=uid,
            role=doc["role"],
            site_ids=tuple(doc.get("site_ids", [])),
            display_name=doc.get("display_name", uid),
            email=doc.get("email", ""),
            local_only=bool(doc.get("local_only", False)),
            languages=tuple(doc.get("languages", ["hinglish"])),
        )

    def public(self) -> dict:
        return {
            "uid": self.uid,
            "role": self.role,
            "site_ids": list(self.site_ids),
            "display_name": self.display_name,
            "local_only": self.local_only,
        }
