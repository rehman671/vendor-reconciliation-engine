"""Statement ingestion.

Vendors send CSV. They do not agree on column names, date formats, or whether
a footer control row exists. Ingestion's job is to turn all of that into
``VendorStatementLine`` rows without ever discarding what was actually sent.

Two rules hold here:

1. ``raw_reference`` is stored verbatim. Normalization writes to a different
   column, so an incorrect normalizer can be fixed and replayed rather than
   having destroyed the evidence.
2. A malformed line becomes a rejected line with a reason, never a silent skip.
   A statement that half-loaded must look different from one that fully loaded.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import StringIO
from typing import Iterable, List, Optional

from django.utils import timezone

from .models import StatementBatch, Vendor, VendorStatementLine
from .normalizers import normalize

# Vendors name their columns differently. Map every alias we have seen onto our
# own field names, and fail loudly on a header we do not recognize.
COLUMN_ALIASES = {
    "reference": {"reference", "ref", "txn_ref", "transaction_id", "description"},
    "amount": {"amount", "value", "gross_amount", "amt"},
    "currency": {"currency", "ccy", "curr"},
    "posted_at": {"posted_at", "date", "posting_date", "value_date", "timestamp"},
}

DATE_FORMATS = [
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y",
    "%m/%d/%Y",
]


@dataclass
class RejectedLine:
    line_number: int
    raw: str
    reason: str


@dataclass
class IngestResult:
    batch: StatementBatch
    lines: List[VendorStatementLine] = field(default_factory=list)
    rejected: List[RejectedLine] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.rejected


def _resolve_columns(header: Iterable[str]) -> dict:
    """Map this vendor's header row onto our field names."""
    lowered = {h.strip().lower(): h for h in header}
    resolved = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in lowered:
                resolved[field_name] = lowered[alias]
                break
    missing = {"reference", "amount", "posted_at"} - set(resolved)
    if missing:
        raise ValueError(
            f"Statement header is missing required columns: {sorted(missing)}"
        )
    return resolved


def _parse_datetime(value: str) -> Optional[datetime]:
    """Parse a vendor timestamp, tolerating the formats vendors actually send.

    ISO 8601 is tried first because it is the only format here that can carry a
    timezone offset. Falling straight through to ``strptime`` would reject
    ``2026-08-01T10:00:00+00:00`` as unparseable and quietly drop the line.
    """
    value = value.strip()
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        parsed = None

    if parsed is None:
        for fmt in DATE_FORMATS:
            try:
                parsed = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue

    if parsed is None:
        return None
    return timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed


def _parse_amount(value: str) -> Optional[Decimal]:
    """Handle thousands separators, currency symbols, and parenthesized negatives."""
    cleaned = value.strip().replace(",", "").replace("$", "")
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1]
    try:
        amount = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    return -amount if negative else amount


def ingest_csv(vendor: Vendor, filename: str, content: str) -> IngestResult:
    """Load one vendor statement file into unsaved ``VendorStatementLine`` rows."""
    reader = csv.DictReader(StringIO(content))
    if reader.fieldnames is None:
        raise ValueError("Statement file is empty")
    columns = _resolve_columns(reader.fieldnames)

    batch = StatementBatch(vendor=vendor, filename=filename)
    result = IngestResult(batch=batch)
    declared_total: Optional[Decimal] = None

    for index, row in enumerate(reader, start=1):
        raw_reference = (row.get(columns["reference"]) or "").strip()

        # Some vendors close the file with a control row rather than a footer.
        if raw_reference.upper() in {"TOTAL", "CONTROL", "SUM"}:
            declared_total = _parse_amount(row.get(columns["amount"], "") or "")
            continue

        amount = _parse_amount(row.get(columns["amount"], "") or "")
        posted_at = _parse_datetime(row.get(columns["posted_at"], "") or "")

        if not raw_reference:
            result.rejected.append(RejectedLine(index, str(row), "empty reference"))
            continue
        if amount is None:
            result.rejected.append(RejectedLine(index, str(row), "unparseable amount"))
            continue
        if posted_at is None:
            result.rejected.append(RejectedLine(index, str(row), "unparseable date"))
            continue

        currency_column = columns.get("currency")
        currency = (row.get(currency_column) or "USD").strip().upper() if currency_column else "USD"

        result.lines.append(
            VendorStatementLine(
                batch=batch,
                vendor=vendor,
                raw_reference=raw_reference,
                normalized_reference=normalize(raw_reference, vendor.reference_format),
                amount=amount,
                currency=currency or "USD",
                posted_at=posted_at,
                line_number=index,
            )
        )

    batch.line_count = len(result.lines)
    batch.declared_total = declared_total
    return result


def persist(result: IngestResult) -> StatementBatch:
    """Save an ingest result. Batch and lines land together or not at all."""
    from django.db import transaction as db_transaction

    with db_transaction.atomic():
        result.batch.save()
        for line in result.lines:
            line.batch = result.batch
        VendorStatementLine.objects.bulk_create(result.lines)
    return result.batch
