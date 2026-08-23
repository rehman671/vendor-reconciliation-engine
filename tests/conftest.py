from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from reconciliation.models import (
    InternalTransaction,
    ReferenceFormat,
    StatementBatch,
    Vendor,
    VendorStatementLine,
)


@pytest.fixture
def now():
    return timezone.now().replace(microsecond=0)


@pytest.fixture
def vendor(db):
    return Vendor.objects.create(
        code="ACME",
        name="Acme Payments",
        reference_format=ReferenceFormat.PLAIN,
        amount_tolerance=Decimal("0.01"),
        settlement_window_days=2,
    )


@pytest.fixture
def make_transaction(db, vendor, now):
    def _make(reference, amount, offset_days=0, currency="USD"):
        return InternalTransaction.objects.create(
            reference=reference,
            vendor=vendor,
            amount=Decimal(amount),
            currency=currency,
            occurred_at=now - timedelta(days=offset_days),
        )

    return _make


@pytest.fixture
def batch(db, vendor):
    return StatementBatch.objects.create(
        vendor=vendor, filename="acme_statement.csv", line_count=0
    )


@pytest.fixture
def make_line(db, vendor, batch, now):
    counter = {"n": 0}

    def _make(raw_reference, amount, offset_days=0, currency="USD", normalized=None):
        counter["n"] += 1
        line = VendorStatementLine.objects.create(
            batch=batch,
            vendor=vendor,
            raw_reference=raw_reference,
            normalized_reference=normalized if normalized is not None else "",
            amount=Decimal(amount),
            currency=currency,
            posted_at=now - timedelta(days=offset_days),
            line_number=counter["n"],
        )
        batch.line_count = counter["n"]
        batch.save(update_fields=["line_count"])
        return line

    return _make
