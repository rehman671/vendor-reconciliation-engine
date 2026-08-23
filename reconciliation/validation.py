"""Pre-settlement validation gates.

Settlement files are sent to external parties and turn into money moving.
The engine therefore treats settlement as something a run has to *earn*: every
gate must pass, and a failed gate blocks the run rather than warning about it.

Each gate is a small pure function over a run so that gates can be listed,
tested, and reordered without touching the runner.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, List, Sequence

from .models import MatchType, ReconciliationRun, StatementBatch


@dataclass(frozen=True)
class GateResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class ValidationReport:
    results: Sequence[GateResult]

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def failures(self) -> List[GateResult]:
        return [r for r in self.results if not r.passed]

    def summary(self) -> str:
        if self.passed:
            return f"All {len(self.results)} gates passed"
        names = ", ".join(r.name for r in self.failures)
        return f"{len(self.failures)} of {len(self.results)} gates failed: {names}"


def gate_no_open_exceptions(run: ReconciliationRun) -> GateResult:
    """Any unresolved break blocks settlement. No threshold, no exceptions."""
    open_count = run.exceptions.filter(resolved=False).count()
    return GateResult(
        name="no_open_exceptions",
        passed=open_count == 0,
        detail=f"{open_count} unresolved exceptions" if open_count else "",
    )


def gate_control_total_agrees(run: ReconciliationRun) -> GateResult:
    """Our matched total must agree with the vendor's declared file total.

    Skipped when the vendor sends no footer total, which several do not. A
    skipped gate passes but says so, rather than silently counting as a pass.
    """
    batch: StatementBatch = run.batch
    if batch.declared_total is None:
        return GateResult(
            name="control_total_agrees",
            passed=True,
            detail="vendor sent no control total; gate skipped",
        )
    delta = run.matched_total - batch.declared_total
    tolerance = run.vendor.amount_tolerance
    return GateResult(
        name="control_total_agrees",
        passed=abs(delta) <= tolerance,
        detail=(
            f"matched {run.matched_total} vs declared {batch.declared_total} "
            f"(delta {delta})"
        ),
    )


def gate_all_lines_accounted_for(run: ReconciliationRun) -> GateResult:
    """Every statement line must end up either matched or in an exception.

    This catches the quiet failure mode where a bug drops lines on the floor:
    the run looks clean because the dropped lines never became breaks either.
    """
    batch: StatementBatch = run.batch
    matched = run.matches.count()
    excepted = run.exceptions.filter(statement_line__isnull=False).count()
    accounted = matched + excepted
    return GateResult(
        name="all_lines_accounted_for",
        passed=accounted == batch.line_count,
        detail=(
            f"{accounted} of {batch.line_count} statement lines accounted for"
        ),
    )


def gate_no_low_confidence_matches(run: ReconciliationRun) -> GateResult:
    """Amount-and-date matches are a review signal, not a settlement input."""
    weak = run.matches.filter(match_type=MatchType.AMOUNT_DATE).count()
    return GateResult(
        name="no_low_confidence_matches",
        passed=weak == 0,
        detail=(
            f"{weak} matches were made on amount and date alone and need review"
            if weak
            else ""
        ),
    )


def gate_no_negative_amounts(run: ReconciliationRun) -> GateResult:
    """A settlement line at or below zero is a reversal wearing a disguise."""
    bad = run.matches.filter(transaction__amount__lte=Decimal("0.00")).count()
    return GateResult(
        name="no_negative_amounts",
        passed=bad == 0,
        detail=f"{bad} matched transactions are zero or negative" if bad else "",
    )


GATES: List[Callable[[ReconciliationRun], GateResult]] = [
    gate_no_open_exceptions,
    gate_control_total_agrees,
    gate_all_lines_accounted_for,
    gate_no_low_confidence_matches,
    gate_no_negative_amounts,
]


def validate(run: ReconciliationRun) -> ValidationReport:
    """Run every gate. All gates always run, so one report shows every problem."""
    return ValidationReport(results=[gate(run) for gate in GATES])
