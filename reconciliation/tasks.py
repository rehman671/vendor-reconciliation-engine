"""Celery tasks.

Retry policy reflects what each failure actually means. Ingestion and
reconciliation retry on transient infrastructure problems, because a dropped
database connection should not require a human. Neither retries on a
``ValueError``, because a malformed statement or a refused settlement will fail
identically on every attempt and retrying only delays the alert.
"""

from __future__ import annotations

import logging

from celery import shared_task
from django.db import OperationalError

from .ingest import ingest_csv, persist
from .models import RunState, StatementBatch, Vendor
from .settlement import run_reconciliation

logger = logging.getLogger(__name__)

RETRYABLE = (OperationalError, ConnectionError, TimeoutError)


@shared_task(
    bind=True,
    autoretry_for=RETRYABLE,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=5,
)
def ingest_statement(self, vendor_code: str, filename: str, content: str) -> int:
    """Load a vendor statement and return the batch id."""
    vendor = Vendor.objects.get(code=vendor_code)
    result = ingest_csv(vendor, filename, content)

    if result.rejected:
        # Rejected lines are surfaced immediately. A partially loaded statement
        # that reconciles cleanly is the most dangerous outcome in this system,
        # because the missing lines never become breaks.
        logger.warning(
            "vendor=%s file=%s rejected %d of %d lines: %s",
            vendor_code,
            filename,
            len(result.rejected),
            len(result.rejected) + len(result.lines),
            [(r.line_number, r.reason) for r in result.rejected[:10]],
        )

    batch = persist(result)
    logger.info(
        "vendor=%s file=%s batch=%s loaded %d lines",
        vendor_code,
        filename,
        batch.pk,
        batch.line_count,
    )
    return batch.pk


@shared_task(
    bind=True,
    autoretry_for=RETRYABLE,
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=3,
)
def reconcile_batch(self, batch_id: int, auto_settle: bool = True) -> dict:
    """Reconcile one loaded batch and report the outcome."""
    batch = StatementBatch.objects.select_related("vendor").get(pk=batch_id)
    run, report, settlement = run_reconciliation(
        batch.vendor, batch, auto_settle=auto_settle
    )

    if run.state == RunState.BLOCKED:
        logger.warning(
            "run=%s vendor=%s BLOCKED: %s",
            run.pk,
            batch.vendor.code,
            report.summary(),
        )
    else:
        logger.info(
            "run=%s vendor=%s matched=%d exceptions=%d settled=%s",
            run.pk,
            batch.vendor.code,
            run.matched_count,
            run.exception_count,
            bool(settlement),
        )

    return {
        "run_id": run.pk,
        "state": run.state,
        "matched": run.matched_count,
        "exceptions": run.exception_count,
        "validation": report.summary(),
        "settlement_file": settlement.filename if settlement else None,
    }


@shared_task
def reconcile_all_pending() -> list:
    """Scheduled entry point: reconcile every batch that has no run yet."""
    pending = StatementBatch.objects.filter(runs__isnull=True)
    return [reconcile_batch(batch.pk) for batch in pending]
