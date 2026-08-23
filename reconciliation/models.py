"""Domain model for multi-vendor payment reconciliation.

The shape here mirrors how settlement actually works: we hold our own record of
what we think happened (InternalTransaction), the vendor tells us what they
think happened (VendorStatementLine), and reconciliation is the process of
proving those two agree well enough to pay someone.
"""

from decimal import Decimal

from django.db import models


class ReferenceFormat(models.TextChoices):
    """How a vendor mangles our transaction reference on the way back to us."""

    PLAIN = "plain", "Plain uppercase reference"
    LOWER_UNPADDED = "lower_unpadded", "Lowercased, zero-padding stripped"
    SLASHED_PERIOD = "slashed_period", "Reference with period and branch suffix"
    EMBEDDED = "embedded", "Reference embedded in a free-text description"
    CHECKSUMMED = "checksummed", "Reference with trailing checksum digits"


class Vendor(models.Model):
    """An external payment vendor we settle with."""

    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=128)
    reference_format = models.CharField(
        max_length=32,
        choices=ReferenceFormat.choices,
        default=ReferenceFormat.PLAIN,
    )
    # Vendors round differently. Anything inside this band is not a real break.
    amount_tolerance = models.DecimalField(
        max_digits=10, decimal_places=4, default=Decimal("0.00")
    )
    # How many days either side of our timestamp the vendor may post a line.
    settlement_window_days = models.PositiveSmallIntegerField(default=2)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]

    def __str__(self) -> str:
        return f"{self.code} ({self.name})"


class TransactionStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    SETTLED = "settled", "Settled"
    REVERSED = "reversed", "Reversed"


class InternalTransaction(models.Model):
    """Our own record of a transaction we expect a vendor to confirm."""

    reference = models.CharField(max_length=64, db_index=True)
    vendor = models.ForeignKey(
        Vendor, on_delete=models.PROTECT, related_name="transactions"
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    occurred_at = models.DateTimeField()
    status = models.CharField(
        max_length=16,
        choices=TransactionStatus.choices,
        default=TransactionStatus.PENDING,
    )

    class Meta:
        ordering = ["occurred_at", "reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["vendor", "reference"],
                name="uniq_internal_reference_per_vendor",
            )
        ]
        indexes = [
            models.Index(fields=["vendor", "occurred_at"]),
            models.Index(fields=["vendor", "status"]),
        ]

    def __str__(self) -> str:
        return f"{self.reference} {self.currency} {self.amount}"


class StatementBatch(models.Model):
    """One statement file as delivered by a vendor."""

    vendor = models.ForeignKey(
        Vendor, on_delete=models.PROTECT, related_name="batches"
    )
    filename = models.CharField(max_length=255)
    received_at = models.DateTimeField(auto_now_add=True)
    line_count = models.PositiveIntegerField(default=0)
    declared_total = models.DecimalField(
        max_digits=16, decimal_places=2, null=True, blank=True,
        help_text="Control total from the file footer, when the vendor sends one.",
    )

    class Meta:
        ordering = ["-received_at"]
        verbose_name_plural = "statement batches"

    def __str__(self) -> str:
        return f"{self.vendor.code}:{self.filename}"


class VendorStatementLine(models.Model):
    """A single line as the vendor sent it, plus our normalized view of it.

    ``raw_reference`` is kept verbatim and never edited. Every normalization is
    written to ``normalized_reference`` instead, so that when a match looks
    wrong we can always see what the vendor actually sent.
    """

    batch = models.ForeignKey(
        StatementBatch, on_delete=models.CASCADE, related_name="lines"
    )
    vendor = models.ForeignKey(
        Vendor, on_delete=models.PROTECT, related_name="statement_lines"
    )
    raw_reference = models.CharField(max_length=255)
    normalized_reference = models.CharField(max_length=64, db_index=True, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    posted_at = models.DateTimeField()
    line_number = models.PositiveIntegerField()

    class Meta:
        ordering = ["batch_id", "line_number"]
        indexes = [
            models.Index(fields=["vendor", "normalized_reference"]),
            models.Index(fields=["vendor", "posted_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.raw_reference} -> {self.normalized_reference}"


class RunState(models.TextChoices):
    RUNNING = "running", "Running"
    RECONCILED = "reconciled", "Reconciled"
    BLOCKED = "blocked", "Blocked by validation"
    SETTLED = "settled", "Settlement file emitted"
    FAILED = "failed", "Failed"


class ReconciliationRun(models.Model):
    """One pass of the engine over a vendor's open transactions."""

    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name="runs")
    batch = models.ForeignKey(
        StatementBatch, on_delete=models.PROTECT, related_name="runs"
    )
    state = models.CharField(
        max_length=16, choices=RunState.choices, default=RunState.RUNNING
    )
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    matched_count = models.PositiveIntegerField(default=0)
    exception_count = models.PositiveIntegerField(default=0)
    matched_total = models.DecimalField(
        max_digits=16, decimal_places=2, default=Decimal("0.00")
    )

    class Meta:
        ordering = ["-started_at"]

    def __str__(self) -> str:
        return f"run#{self.pk} {self.vendor.code} [{self.state}]"


class MatchType(models.TextChoices):
    """Which stage produced the match. Ordered most to least trustworthy."""

    EXACT = "exact", "Exact reference match"
    NORMALIZED = "normalized", "Match after reference normalization"
    AMOUNT_DATE = "amount_date", "Amount and date window match, no usable reference"


class Match(models.Model):
    transaction = models.OneToOneField(
        InternalTransaction, on_delete=models.CASCADE, related_name="match"
    )
    statement_line = models.OneToOneField(
        VendorStatementLine, on_delete=models.CASCADE, related_name="match"
    )
    run = models.ForeignKey(
        ReconciliationRun, on_delete=models.CASCADE, related_name="matches"
    )
    match_type = models.CharField(max_length=16, choices=MatchType.choices)
    confidence = models.DecimalField(max_digits=4, decimal_places=3)
    amount_delta = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )

    class Meta:
        ordering = ["run_id", "pk"]
        verbose_name_plural = "matches"

    def __str__(self) -> str:
        return f"{self.transaction.reference} <-> {self.statement_line.raw_reference}"


class ExceptionType(models.TextChoices):
    UNMATCHED_INTERNAL = "unmatched_internal", "We have it, the vendor does not"
    UNMATCHED_VENDOR = "unmatched_vendor", "The vendor has it, we do not"
    AMOUNT_MISMATCH = "amount_mismatch", "Matched but amounts differ beyond tolerance"
    DUPLICATE_REFERENCE = "duplicate_reference", "Reference appears more than once"
    CURRENCY_MISMATCH = "currency_mismatch", "Matched but currencies differ"


class ReconciliationException(models.Model):
    """A break that a human has to look at. Never auto-resolved."""

    run = models.ForeignKey(
        ReconciliationRun, on_delete=models.CASCADE, related_name="exceptions"
    )
    exception_type = models.CharField(max_length=32, choices=ExceptionType.choices)
    transaction = models.ForeignKey(
        InternalTransaction,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="exceptions",
    )
    statement_line = models.ForeignKey(
        VendorStatementLine,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="exceptions",
    )
    detail = models.TextField(blank=True)
    resolved = models.BooleanField(default=False)

    class Meta:
        ordering = ["run_id", "exception_type", "pk"]

    def __str__(self) -> str:
        return f"{self.get_exception_type_display()} (run#{self.run_id})"


class SettlementFile(models.Model):
    """Output artifact. Only ever produced from a run that passed validation."""

    run = models.OneToOneField(
        ReconciliationRun, on_delete=models.CASCADE, related_name="settlement_file"
    )
    filename = models.CharField(max_length=255)
    body = models.TextField()
    control_total = models.DecimalField(max_digits=16, decimal_places=2)
    record_count = models.PositiveIntegerField()
    generated_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.filename
