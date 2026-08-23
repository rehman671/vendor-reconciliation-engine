"""Settlement file generation and the run orchestrator.

``run_reconciliation`` is the one entry point worth reading. It wires ingestion,
matching, validation, and settlement together and enforces the ordering rule
that gives the engine its safety property: a settlement file can only be
produced from a run that has already passed every gate.
"""

from __future__ import annotations

import csv
from decimal import Decimal
from io import StringIO
from typing import Optional

from django.db import transaction as db_transaction
from django.utils import timezone

from .matching import MatchOutcome, match
from .models import (
    InternalTransaction,
    Match,
    ReconciliationException,
    ReconciliationRun,
    RunState,
    SettlementFile,
    StatementBatch,
    TransactionStatus,
    Vendor,
)
from .validation import ValidationReport, validate

SETTLEMENT_COLUMNS = ["record_type", "reference", "currency", "amount", "posted_at"]


def _persist_outcome(run: ReconciliationRun, outcome: MatchOutcome) -> None:
    """Write matches and exceptions for a run in one transaction."""
    with db_transaction.atomic():
        Match.objects.bulk_create(
            [
                Match(
                    transaction=m.transaction,
                    statement_line=m.statement_line,
                    run=run,
                    match_type=m.match_type,
                    confidence=m.confidence,
                    amount_delta=m.amount_delta,
                )
                for m in outcome.matches
            ]
        )
        ReconciliationException.objects.bulk_create(
            [
                ReconciliationException(
                    run=run,
                    exception_type=e.exception_type,
                    transaction=e.transaction,
                    statement_line=e.statement_line,
                    detail=e.detail,
                )
                for e in outcome.exceptions
            ]
        )
        run.matched_count = len(outcome.matches)
        run.exception_count = len(outcome.exceptions)
        run.matched_total = outcome.matched_total
        run.save(
            update_fields=["matched_count", "exception_count", "matched_total"]
        )


def build_settlement_body(run: ReconciliationRun) -> tuple[str, Decimal, int]:
    """Render the settlement file for a reconciled run.

    Format is a header row, one detail row per matched transaction, and a
    trailer carrying the record count and control total. The trailer is the
    receiving system's own check that the file arrived whole.
    """
    buffer = StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(SETTLEMENT_COLUMNS)

    total = Decimal("0.00")
    count = 0
    matches = run.matches.select_related("transaction").order_by(
        "transaction__occurred_at", "transaction__reference"
    )
    for m in matches:
        txn = m.transaction
        writer.writerow(
            [
                "D",
                txn.reference,
                txn.currency,
                f"{txn.amount:.2f}",
                txn.occurred_at.isoformat(),
            ]
        )
        total += txn.amount
        count += 1

    writer.writerow(["T", f"COUNT={count}", "", f"{total:.2f}", ""])
    return buffer.getvalue(), total, count


def emit_settlement_file(run: ReconciliationRun) -> SettlementFile:
    """Produce the settlement artifact. Refuses to run unless the run is reconciled."""
    if run.state != RunState.RECONCILED:
        raise ValueError(
            f"Refusing to settle run#{run.pk}: state is {run.state}, "
            f"expected {RunState.RECONCILED}"
        )

    body, total, count = build_settlement_body(run)
    filename = (
        f"SETTLE_{run.vendor.code}_"
        f"{timezone.now().strftime('%Y%m%d_%H%M%S')}_run{run.pk}.csv"
    )

    with db_transaction.atomic():
        settlement = SettlementFile.objects.create(
            run=run,
            filename=filename,
            body=body,
            control_total=total,
            record_count=count,
        )
        InternalTransaction.objects.filter(
            match__run=run
        ).update(status=TransactionStatus.SETTLED)
        run.state = RunState.SETTLED
        run.finished_at = timezone.now()
        run.save(update_fields=["state", "finished_at"])

    return settlement


def run_reconciliation(
    vendor: Vendor,
    batch: StatementBatch,
    auto_settle: bool = True,
) -> tuple[ReconciliationRun, ValidationReport, Optional[SettlementFile]]:
    """Reconcile one vendor statement end to end.

    Returns the run, the validation report, and the settlement file when one was
    produced. A blocked run is a normal outcome, not an error: it means the gates
    did their job, and the run stays in the database for someone to work through.
    """
    run = ReconciliationRun.objects.create(vendor=vendor, batch=batch)

    try:
        transactions = list(
            InternalTransaction.objects.filter(
                vendor=vendor, status=TransactionStatus.PENDING
            )
        )
        lines = list(batch.lines.all())

        outcome = match(vendor, transactions, lines)
        _persist_outcome(run, outcome)

        report = validate(run)
        run.state = RunState.RECONCILED if report.passed else RunState.BLOCKED
        run.save(update_fields=["state"])

        settlement = None
        if report.passed and auto_settle:
            settlement = emit_settlement_file(run)
        elif not report.passed:
            run.finished_at = timezone.now()
            run.save(update_fields=["finished_at"])

        return run, report, settlement

    except Exception:
        run.state = RunState.FAILED
        run.finished_at = timezone.now()
        run.save(update_fields=["state", "finished_at"])
        raise
