"""Seed and reset synthetic demo data.

    uv run python -m app.seed seed            # create Sabzi Depot, users and orders (emulator)
    uv run python -m app.seed reset           # wipe and re-seed the demo site (emulator)
    uv run python -m app.seed reset --allow-disposable-hosted --site sabzi-depot
                                              # hosted: only for a site whose document has disposable=true

All names, orders and suppliers are fictional.
"""

from __future__ import annotations

import argparse
import sys

from google.cloud import firestore

from .config import get_settings
from .store import make_client, utcnow

DEMO_SITE = "sabzi-depot"
OTHER_SITE = "mandi-two"

SITE_COLLECTIONS = (
    "orders",
    "stock",
    "drafts",
    "readbacks",
    "receipts",
    "receipt_keys",
    "movements",
    "cases",
    "operations",
    "audit",
    "sessions",
    "metrics",
)

USERS = {
    "u-rina": {
        "display_name": "Rina (receiver)",
        "role": "receiver",
        "site_ids": [DEMO_SITE],
        "email": "rina@sabzi-depot.example",
    },
    "u-dev": {
        "display_name": "Dev (second receiver)",
        "role": "receiver",
        "site_ids": [DEMO_SITE],
        "email": "dev@sabzi-depot.example",
    },
    "u-arjun": {
        "display_name": "Arjun (supervisor)",
        "role": "supervisor",
        "site_ids": [DEMO_SITE],
        "email": "arjun@sabzi-depot.example",
    },
    "u-kabir": {
        "display_name": "Kabir (receiver, Mandi Two)",
        "role": "receiver",
        "site_ids": [OTHER_SITE],
        "email": "kabir@mandi-two.example",
    },
    "u-meera": {
        "display_name": "Meera (supervisor, Mandi Two)",
        "role": "supervisor",
        "site_ids": [OTHER_SITE],
        "email": "meera@mandi-two.example",
    },
}

TOMATO = {
    "sku": "TOM-CRATE",
    "item_name": "Tomatoes",
    "item_name_hi": "tamatar",
    "aliases": ["tomato", "tomatoes", "tamatar", "टमाटर"],
    "unit": "crate",
}


def _order(po_digits: str, expected: int, supplier: str, item: dict = TOMATO) -> dict:
    return {
        "po": f"PO-{po_digits}",
        "po_digits": po_digits,
        "supplier": supplier,
        **item,
        "expected_qty": expected,
        "shipment_id": f"SHP-{po_digits}-1",
        "status": "open",
        "receipt_id": None,
        "created_at": utcnow(),
    }


def demo_orders(bench_orders: int = 0) -> list[dict]:
    orders = [
        _order("1042", 20, "Kisan Fresh Traders (fictional)"),
        _order("1047", 12, "Nashik Valley Produce (fictional)"),
    ]
    orders += [_order(str(2001 + i), 20, "Benchmark Supplier (synthetic)") for i in range(bench_orders)]
    return orders


def seed_site(
    db: firestore.Client, site_id: str, name: str, orders: list[dict], disposable: bool = True
) -> None:
    site = db.collection("sites").document(site_id)
    site.set(
        {
            "site_id": site_id,
            "name": name,
            "disposable": disposable,
            "timezone": "Asia/Kolkata",
            "synthetic": True,
        }
    )
    for order in orders:
        site.collection("orders").document(order["po"]).set(order)
    skus = {o["sku"]: o["unit"] for o in orders}
    for sku, unit in skus.items():
        site.collection("stock").document(sku).set(
            {
                "sku": sku,
                "unit": unit,
                "available": 0,
                "held": 0,
                "written_off": 0,
                "version": 0,
                "updated_at": utcnow(),
            }
        )


def seed_users(db: firestore.Client) -> None:
    for uid, doc in USERS.items():
        db.collection("users").document(uid).set(
            {**doc, "local_only": True, "languages": ["hinglish", "english"]}
        )


def wipe_site(db: firestore.Client, site_id: str) -> int:
    site = db.collection("sites").document(site_id)
    removed = 0
    for name in SITE_COLLECTIONS:
        for snap in site.collection(name).stream():
            if name == "sessions":
                for ev in snap.reference.collection("events").stream():
                    ev.reference.delete()
            snap.reference.delete()
            removed += 1
    return removed


def seed_all(db: firestore.Client, bench_orders: int = 0) -> None:
    seed_users(db)
    seed_site(db, DEMO_SITE, "Sabzi Depot (fictional)", demo_orders(bench_orders))
    seed_site(
        db, OTHER_SITE, "Mandi Two (fictional)", [_order("1042", 15, "Other Site Supplier (fictional)")]
    )


def guard_reset(
    db: firestore.Client, site_id: str, uses_emulator: bool, allow_hosted: bool, allow_missing: bool = False
) -> None:
    """Writes that zero stock are limited to the emulator or a site explicitly marked disposable."""
    if uses_emulator:
        return
    if not allow_hosted:
        raise SystemExit(
            "Refusing: not connected to the Firestore emulator. Pass --allow-disposable-hosted for a disposable demo site."
        )
    snap = db.collection("sites").document(site_id).get()
    if not snap.exists and allow_missing:
        return
    if not snap.exists or snap.to_dict().get("disposable") is not True:
        raise SystemExit(f"Refusing: {site_id} is not marked disposable=true.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=["seed", "reset", "grant"])
    parser.add_argument("--site", default=DEMO_SITE)
    parser.add_argument(
        "--bench-orders",
        type=int,
        default=0,
        help="extra synthetic 20-crate orders PO-2001.. for paired trials",
    )
    parser.add_argument("--allow-disposable-hosted", action="store_true")
    parser.add_argument("--email", help="grant: Google account email that signs in through IAP")
    parser.add_argument("--role", choices=["receiver", "supervisor"], help="grant: role for --email")
    parser.add_argument("--name", default="", help="grant: display name")
    args = parser.parse_args(argv)

    settings = get_settings()
    if not settings.uses_emulator and settings.app_env == "local":
        print("Set FIRESTORE_EMULATOR_HOST to seed the emulator.", file=sys.stderr)
        return 2
    db = make_client(settings)
    if args.command == "grant":
        if not (args.email and args.role):
            parser.error("grant needs --email and --role")
        uid = "u-" + args.email.split("@")[0].replace(".", "-").lower()
        db.collection("users").document(uid).set(
            {
                "display_name": args.name or args.email,
                "role": args.role,
                "site_ids": [args.site],
                "email": args.email.lower(),
                "local_only": False,
                "languages": ["hinglish", "english"],
            }
        )
        print(f"Granted {args.role} at {args.site} to {args.email} as {uid}.")
        return 0
    guard_reset(
        db,
        args.site,
        settings.uses_emulator,
        args.allow_disposable_hosted,
        allow_missing=args.command == "seed",
    )
    if args.command == "reset":
        removed = wipe_site(db, args.site)
        print(f"Removed {removed} documents from {args.site}.")
    if settings.uses_emulator or settings.public_demo:
        seed_all(db, args.bench_orders)
    else:
        snap = db.collection("sites").document(args.site).get()
        name = (
            (snap.to_dict() or {}).get("name", "Sabzi Depot (fictional)")
            if snap.exists
            else "Sabzi Depot (fictional)"
        )
        seed_site(db, args.site, name, demo_orders(args.bench_orders))
    print(f"Seeded {args.site}: PO-1042 (20 tomato crates), PO-1047 (12 tomato crates), stock at zero.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
