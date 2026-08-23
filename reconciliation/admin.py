"""Admin registration.

The exception list is the screen an operations team actually lives in, so it is
filterable by type and run and shows the detail text inline.
"""

from django.contrib import admin

from .models import (
    InternalTransaction,
    Match,
    ReconciliationException,
    ReconciliationRun,
    SettlementFile,
    StatementBatch,
    Vendor,
    VendorStatementLine,
)


@admin.register(Vendor)
class VendorAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "reference_format", "amount_tolerance", "active")
    list_filter = ("reference_format", "active")
    search_fields = ("code", "name")


@admin.register(InternalTransaction)
class InternalTransactionAdmin(admin.ModelAdmin):
    list_display = ("reference", "vendor", "amount", "currency", "status", "occurred_at")
    list_filter = ("vendor", "status", "currency")
    search_fields = ("reference",)
    date_hierarchy = "occurred_at"


@admin.register(StatementBatch)
class StatementBatchAdmin(admin.ModelAdmin):
    list_display = ("filename", "vendor", "line_count", "declared_total", "received_at")
    list_filter = ("vendor",)


@admin.register(VendorStatementLine)
class VendorStatementLineAdmin(admin.ModelAdmin):
    list_display = (
        "raw_reference",
        "normalized_reference",
        "vendor",
        "amount",
        "posted_at",
    )
    list_filter = ("vendor",)
    search_fields = ("raw_reference", "normalized_reference")


@admin.register(ReconciliationRun)
class ReconciliationRunAdmin(admin.ModelAdmin):
    list_display = (
        "pk",
        "vendor",
        "state",
        "matched_count",
        "exception_count",
        "matched_total",
        "started_at",
    )
    list_filter = ("state", "vendor")


@admin.register(Match)
class MatchAdmin(admin.ModelAdmin):
    list_display = ("transaction", "statement_line", "match_type", "confidence", "amount_delta")
    list_filter = ("match_type", "run__vendor")


@admin.register(ReconciliationException)
class ReconciliationExceptionAdmin(admin.ModelAdmin):
    list_display = ("pk", "run", "exception_type", "resolved", "detail")
    list_filter = ("exception_type", "resolved", "run__vendor")
    search_fields = ("detail",)


@admin.register(SettlementFile)
class SettlementFileAdmin(admin.ModelAdmin):
    list_display = ("filename", "run", "record_count", "control_total", "generated_at")
    readonly_fields = ("body",)
