"""Ingestion, validation gates, and the end-to-end run.

The headline assertion is ``test_blocked_run_produces_no_settlement_file``:
the engine's whole reason for existing is that a run with an unexplained break
cannot turn into money leaving the building.
"""

from decimal import Decimal

import pytest

from reconciliation.ingest import ingest_csv, persist
from reconciliation.models import (
    ReferenceFormat,
    RunState,
    SettlementFile,
    TransactionStatus,
)
from reconciliation.settlement import emit_settlement_file, run_reconciliation
from reconciliation.validation import validate

CSV_STANDARD = """reference,amount,currency,posted_at
TXN-00000123,100.00,USD,2026-08-01 10:00:00
TXN-00000124,250.50,USD,2026-08-01 11:00:00
TOTAL,350.50,USD,2026-08-01 12:00:00
"""

CSV_ALIASED_HEADERS = """ref,gross_amount,ccy,value_date
TXN-00000123,"1,100.00",USD,01/08/2026
"""

CSV_MESSY = """reference,amount,currency,posted_at
TXN-00000123,100.00,USD,2026-08-01 10:00:00
,50.00,USD,2026-08-01 10:00:00
TXN-00000125,not-a-number,USD,2026-08-01 10:00:00
TXN-00000126,75.00,USD,definitely-not-a-date
"""


def test_ingest_reads_standard_file(vendor):
    result = ingest_csv(vendor, "acme.csv", CSV_STANDARD)

    assert len(result.lines) == 2
    assert result.clean
    assert result.batch.declared_total == Decimal("350.50")
    assert result.batch.line_count == 2


def test_ingest_resolves_vendor_column_aliases(vendor):
    """Vendors name columns differently. Same file, different header words."""
    result = ingest_csv(vendor, "acme.csv", CSV_ALIASED_HEADERS)

    assert len(result.lines) == 1
    assert result.lines[0].amount == Decimal("1100.00")
    assert result.lines[0].currency == "USD"


def test_ingest_rejects_bad_lines_instead_of_skipping_them(vendor):
    """A partially loaded statement must be visibly partial."""
    result = ingest_csv(vendor, "acme.csv", CSV_MESSY)

    assert len(result.lines) == 1
    assert not result.clean
    reasons = sorted(r.reason for r in result.rejected)
    assert reasons == ["empty reference", "unparseable amount", "unparseable date"]


def test_ingest_raises_on_unrecognizable_header(vendor):
    with pytest.raises(ValueError, match="missing required columns"):
        ingest_csv(vendor, "acme.csv", "foo,bar\n1,2\n")


def test_ingest_normalizes_on_the_way_in(vendor):
    vendor.reference_format = ReferenceFormat.SLASHED_PERIOD
    vendor.save()
    csv_body = "reference,amount,posted_at\n123/2026/KHI,100.00,2026-08-01\n"

    result = ingest_csv(vendor, "acme.csv", csv_body)

    assert result.lines[0].raw_reference == "123/2026/KHI"
    assert result.lines[0].normalized_reference == "TXN-00000123"


def test_clean_run_settles(vendor, make_transaction, now):
    make_transaction("TXN-00000123", "100.00")
    make_transaction("TXN-00000124", "250.50")
    body = (
        "reference,amount,currency,posted_at\n"
        f"TXN-00000123,100.00,USD,{now.isoformat()}\n"
        f"TXN-00000124,250.50,USD,{now.isoformat()}\n"
    )
    batch = persist(ingest_csv(vendor, "acme.csv", body))

    run, report, settlement = run_reconciliation(vendor, batch)

    assert report.passed, report.summary()
    assert run.state == RunState.SETTLED
    assert settlement is not None
    assert settlement.record_count == 2
    assert settlement.control_total == Decimal("350.50")
    assert "COUNT=2" in settlement.body
    assert settlement.body.strip().endswith("350.50,")


def test_settled_transactions_are_marked_settled(vendor, make_transaction, now):
    txn = make_transaction("TXN-00000123", "100.00")
    body = (
        "reference,amount,currency,posted_at\n"
        f"TXN-00000123,100.00,USD,{now.isoformat()}\n"
    )
    batch = persist(ingest_csv(vendor, "acme.csv", body))

    run_reconciliation(vendor, batch)

    txn.refresh_from_db()
    assert txn.status == TransactionStatus.SETTLED


def test_blocked_run_produces_no_settlement_file(vendor, make_transaction, now):
    """The core safety property. An unexplained break stops the money."""
    make_transaction("TXN-00000123", "100.00")
    make_transaction("TXN-00000124", "250.50")
    # The vendor only reports one of the two transactions.
    body = (
        "reference,amount,currency,posted_at\n"
        f"TXN-00000123,100.00,USD,{now.isoformat()}\n"
    )
    batch = persist(ingest_csv(vendor, "acme.csv", body))

    run, report, settlement = run_reconciliation(vendor, batch)

    assert not report.passed
    assert run.state == RunState.BLOCKED
    assert settlement is None
    assert SettlementFile.objects.count() == 0
    assert "no_open_exceptions" in report.summary()


def test_settlement_cannot_be_forced_on_a_blocked_run(vendor, make_transaction, now):
    """Calling the emitter directly is refused too, not just via the orchestrator."""
    make_transaction("TXN-00000123", "100.00")
    make_transaction("TXN-00000124", "250.50")
    body = (
        "reference,amount,currency,posted_at\n"
        f"TXN-00000123,100.00,USD,{now.isoformat()}\n"
    )
    batch = persist(ingest_csv(vendor, "acme.csv", body))
    run, _, _ = run_reconciliation(vendor, batch)

    with pytest.raises(ValueError, match="Refusing to settle"):
        emit_settlement_file(run)


def test_control_total_disagreement_blocks_the_run(vendor, make_transaction, now):
    """We matched everything, but the vendor's own footer says a different number."""
    make_transaction("TXN-00000123", "100.00")
    body = (
        "reference,amount,currency,posted_at\n"
        f"TXN-00000123,100.00,USD,{now.isoformat()}\n"
        f"TOTAL,999.00,USD,{now.isoformat()}\n"
    )
    batch = persist(ingest_csv(vendor, "acme.csv", body))

    run, report, settlement = run_reconciliation(vendor, batch)

    assert not report.passed
    assert settlement is None
    failures = {r.name for r in report.failures}
    assert "control_total_agrees" in failures


def test_low_confidence_match_blocks_settlement(vendor, make_transaction, now):
    """An amount-and-date match is a review item, never a settlement input."""
    make_transaction("TXN-00000123", "100.00")
    body = (
        "reference,amount,currency,posted_at\n"
        f"MISC PAYMENT,100.00,USD,{now.isoformat()}\n"
    )
    batch = persist(ingest_csv(vendor, "acme.csv", body))

    run, report, settlement = run_reconciliation(vendor, batch)

    assert run.matched_count == 1
    assert settlement is None
    assert "no_low_confidence_matches" in {r.name for r in report.failures}


def test_all_gates_run_so_one_report_shows_every_problem(
    vendor, make_transaction, now
):
    make_transaction("TXN-00000123", "100.00")
    make_transaction("TXN-00000124", "250.50")
    body = (
        "reference,amount,currency,posted_at\n"
        f"MISC PAYMENT,100.00,USD,{now.isoformat()}\n"
        f"TOTAL,999.00,USD,{now.isoformat()}\n"
    )
    batch = persist(ingest_csv(vendor, "acme.csv", body))
    run, _, _ = run_reconciliation(vendor, batch)

    report = validate(run)

    assert len(report.results) == 5
    assert len(report.failures) >= 3
