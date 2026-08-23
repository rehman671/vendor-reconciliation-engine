"""Seed a demo dataset covering every failure mode the engine handles.

    python manage.py seed_demo

Creates five vendors, one per reference format, and generates statements that
deliberately include the breaks worth demonstrating: a missing transaction, an
amount outside tolerance, a duplicate reference, an unreadable reference, and a
vendor-side transaction we never booked. Two vendors are seeded clean so the
happy path is visible too.
"""

from __future__ import annotations

import random
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.utils import timezone

from reconciliation.ingest import ingest_csv, persist
from reconciliation.models import (
    InternalTransaction,
    ReferenceFormat,
    RunState,
    Vendor,
)
from reconciliation.settlement import run_reconciliation

VENDOR_SPECS = [
    ("ACME", "Acme Payments", ReferenceFormat.PLAIN, "0.00", True),
    ("BOLT", "Bolt Gateway", ReferenceFormat.LOWER_UNPADDED, "0.01", True),
    ("CIVIC", "Civic Bank", ReferenceFormat.SLASHED_PERIOD, "0.05", False),
    ("DELTA", "Delta Processing", ReferenceFormat.EMBEDDED, "0.00", False),
    ("ECHO", "Echo Settlements", ReferenceFormat.CHECKSUMMED, "0.02", False),
]


def spell(reference: str, fmt: str, digits: str) -> str:
    """Render our canonical reference the way this vendor would write it."""
    if fmt == ReferenceFormat.PLAIN:
        return reference
    if fmt == ReferenceFormat.LOWER_UNPADDED:
        return f"txn{int(digits)}"
    if fmt == ReferenceFormat.SLASHED_PERIOD:
        return f"{int(digits)}/2026/KHI"
    if fmt == ReferenceFormat.EMBEDDED:
        return f"PAYMENT FOR ORDER {random.randint(10000, 99999)} REF {reference} THANK YOU"
    if fmt == ReferenceFormat.CHECKSUMMED:
        return f"{reference}-{int(digits) % 97:02d}"
    return reference


class Command(BaseCommand):
    help = "Seed demo vendors, transactions, and statements, then reconcile them."

    def add_arguments(self, parser):
        parser.add_argument("--per-vendor", type=int, default=25)
        parser.add_argument("--seed", type=int, default=20260823)

    def handle(self, *args, **options):
        random.seed(options["seed"])
        now = timezone.now()
        counter = 1000

        self.stdout.write("Seeding vendors and transactions")
        for code, name, fmt, tolerance, clean in VENDOR_SPECS:
            vendor, _ = Vendor.objects.get_or_create(
                code=code,
                defaults={
                    "name": name,
                    "reference_format": fmt,
                    "amount_tolerance": Decimal(tolerance),
                },
            )

            rows = []
            for offset in range(options["per_vendor"]):
                counter += 1
                digits = str(counter)
                reference = f"TXN-{digits.zfill(8)}"
                amount = Decimal(random.randrange(500, 250_000)) / Decimal("100")
                occurred = now - timedelta(hours=offset)

                InternalTransaction.objects.create(
                    reference=reference,
                    vendor=vendor,
                    amount=amount,
                    currency="USD",
                    occurred_at=occurred,
                )
                rows.append((reference, digits, amount, occurred))

            statement = self._build_statement(vendor, fmt, rows, clean, now)
            batch = persist(ingest_csv(vendor, f"{code.lower()}_demo.csv", statement))
            run, report, settlement = run_reconciliation(vendor, batch)

            marker = "SETTLED" if run.state == RunState.SETTLED else "BLOCKED"
            self.stdout.write(
                f"  {code:<6} {marker:<8} matched={run.matched_count:<3} "
                f"exceptions={run.exception_count:<3} {report.summary()}"
            )

        self.stdout.write(self.style.SUCCESS("\nDone. Inspect runs in /admin/."))

    def _build_statement(self, vendor, fmt, rows, clean, now) -> str:
        lines = ["reference,amount,currency,posted_at"]
        total = Decimal("0.00")

        for index, (reference, digits, amount, occurred) in enumerate(rows):
            if not clean:
                # Drop one transaction entirely: we booked it, vendor never paid.
                if index == 3:
                    continue
                # Report one at the wrong amount, outside tolerance.
                if index == 5:
                    amount = amount + Decimal("13.37")
                # Send one twice under the same reference.
                if index == 7:
                    lines.append(
                        f"{spell(reference, fmt, digits)},{amount:.2f},USD,"
                        f"{occurred.isoformat()}"
                    )
                    total += amount
                # Send one with an unreadable reference.
                if index == 9:
                    lines.append(f"MISC SETTLEMENT,{amount:.2f},USD,{occurred.isoformat()}")
                    total += amount
                    continue

            lines.append(
                f"{spell(reference, fmt, digits)},{amount:.2f},USD,{occurred.isoformat()}"
            )
            total += amount

        if not clean:
            # A transaction the vendor claims and we have no record of.
            lines.append(f"TXN-09999999,88.88,USD,{now.isoformat()}")
            total += Decimal("88.88")

        lines.append(f"TOTAL,{total:.2f},USD,{now.isoformat()}")
        return "\n".join(lines) + "\n"
