"""The matching engine.

Matching runs in stages, most trustworthy first. Each stage only sees what
earlier stages could not claim, so a weak signal can never steal a transaction
that a strong signal would have matched.

Stage 1  exact         raw references are equal
Stage 2  normalized    references agree once vendor spelling is normalized
Stage 3  amount+date   no usable reference, but amount and timing agree uniquely

Stage 3 is deliberately the only fuzzy stage, and it refuses to guess: if more
than one candidate fits, it matches nothing and lets the line become an
exception. An ambiguous automatic match in settlement is worse than no match,
because nobody reviews a match that looks successful.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .models import (
    ExceptionType,
    InternalTransaction,
    MatchType,
    Vendor,
    VendorStatementLine,
)
from .normalizers import normalize, normalize_internal

# Confidence is reported per stage rather than computed, so that "why did this
# match" has one obvious answer during an audit.
STAGE_CONFIDENCE = {
    MatchType.EXACT: Decimal("1.000"),
    MatchType.NORMALIZED: Decimal("0.950"),
    MatchType.AMOUNT_DATE: Decimal("0.600"),
}


@dataclass
class ProposedMatch:
    transaction: InternalTransaction
    statement_line: VendorStatementLine
    match_type: str
    confidence: Decimal
    amount_delta: Decimal


@dataclass
class ProposedException:
    exception_type: str
    transaction: Optional[InternalTransaction] = None
    statement_line: Optional[VendorStatementLine] = None
    detail: str = ""


@dataclass
class MatchOutcome:
    matches: List[ProposedMatch] = field(default_factory=list)
    exceptions: List[ProposedException] = field(default_factory=list)

    @property
    def matched_total(self) -> Decimal:
        return sum((m.transaction.amount for m in self.matches), Decimal("0.00"))


def _within_tolerance(a: Decimal, b: Decimal, tolerance: Decimal) -> bool:
    return abs(a - b) <= tolerance


def _index_by_reference(
    lines: Iterable[VendorStatementLine],
) -> Tuple[Dict[str, List[VendorStatementLine]], List[VendorStatementLine]]:
    """Bucket lines by normalized reference. Lines without one are returned separately."""
    indexed: Dict[str, List[VendorStatementLine]] = {}
    unreferenced: List[VendorStatementLine] = []
    for line in lines:
        if line.normalized_reference:
            indexed.setdefault(line.normalized_reference, []).append(line)
        else:
            unreferenced.append(line)
    return indexed, unreferenced


def match(
    vendor: Vendor,
    transactions: Sequence[InternalTransaction],
    statement_lines: Sequence[VendorStatementLine],
) -> MatchOutcome:
    """Reconcile one vendor's transactions against one statement batch."""
    outcome = MatchOutcome()
    tolerance = vendor.amount_tolerance
    window = timedelta(days=vendor.settlement_window_days)

    # Normalize both sides into the same space before any comparison happens.
    # Doing this lazily inside the match loop is the bug this whole module
    # exists to prevent.
    for line in statement_lines:
        if not line.normalized_reference:
            line.normalized_reference = normalize(
                line.raw_reference, vendor.reference_format
            )

    by_reference, unreferenced = _index_by_reference(statement_lines)

    # A reference appearing twice on one statement is never safe to match.
    # Both copies are quarantined so a duplicate payment cannot be settled.
    for reference, group in list(by_reference.items()):
        if len(group) > 1:
            for line in group:
                outcome.exceptions.append(
                    ProposedException(
                        exception_type=ExceptionType.DUPLICATE_REFERENCE,
                        statement_line=line,
                        detail=(
                            f"Reference {reference} appears on "
                            f"{len(group)} statement lines"
                        ),
                    )
                )
            del by_reference[reference]

    claimed_lines: set[int] = set()
    unmatched_transactions: List[InternalTransaction] = []

    for transaction in transactions:
        canonical_ref = normalize_internal(transaction.reference)
        candidates = by_reference.get(canonical_ref, [])
        line = next((c for c in candidates if id(c) not in claimed_lines), None)

        if line is None:
            unmatched_transactions.append(transaction)
            continue

        if line.currency != transaction.currency:
            outcome.exceptions.append(
                ProposedException(
                    exception_type=ExceptionType.CURRENCY_MISMATCH,
                    transaction=transaction,
                    statement_line=line,
                    detail=(
                        f"We booked {transaction.currency}, "
                        f"vendor reported {line.currency}"
                    ),
                )
            )
            claimed_lines.add(id(line))
            continue

        delta = transaction.amount - line.amount
        if not _within_tolerance(transaction.amount, line.amount, tolerance):
            outcome.exceptions.append(
                ProposedException(
                    exception_type=ExceptionType.AMOUNT_MISMATCH,
                    transaction=transaction,
                    statement_line=line,
                    detail=(
                        f"Difference of {delta} exceeds tolerance {tolerance}"
                    ),
                )
            )
            claimed_lines.add(id(line))
            continue

        match_type = (
            MatchType.EXACT
            if transaction.reference == line.raw_reference
            else MatchType.NORMALIZED
        )
        outcome.matches.append(
            ProposedMatch(
                transaction=transaction,
                statement_line=line,
                match_type=match_type,
                confidence=STAGE_CONFIDENCE[match_type],
                amount_delta=delta,
            )
        )
        claimed_lines.add(id(line))

    # Stage 3: transactions with no reference match, against lines whose
    # reference was unreadable. Unique fit only.
    still_unmatched: List[InternalTransaction] = []
    for transaction in unmatched_transactions:
        fits = [
            line
            for line in unreferenced
            if id(line) not in claimed_lines
            and line.currency == transaction.currency
            and _within_tolerance(transaction.amount, line.amount, tolerance)
            and abs(line.posted_at - transaction.occurred_at) <= window
        ]
        if len(fits) == 1:
            line = fits[0]
            outcome.matches.append(
                ProposedMatch(
                    transaction=transaction,
                    statement_line=line,
                    match_type=MatchType.AMOUNT_DATE,
                    confidence=STAGE_CONFIDENCE[MatchType.AMOUNT_DATE],
                    amount_delta=transaction.amount - line.amount,
                )
            )
            claimed_lines.add(id(line))
        else:
            if len(fits) > 1:
                # Ambiguity is reported, not resolved.
                outcome.exceptions.append(
                    ProposedException(
                        exception_type=ExceptionType.UNMATCHED_INTERNAL,
                        transaction=transaction,
                        detail=(
                            f"{len(fits)} statement lines fit on amount and date; "
                            "refusing to guess"
                        ),
                    )
                )
            else:
                still_unmatched.append(transaction)

    for transaction in still_unmatched:
        outcome.exceptions.append(
            ProposedException(
                exception_type=ExceptionType.UNMATCHED_INTERNAL,
                transaction=transaction,
                detail="No statement line found for this transaction",
            )
        )

    for line in statement_lines:
        if id(line) not in claimed_lines and not any(
            e.statement_line is line for e in outcome.exceptions
        ):
            outcome.exceptions.append(
                ProposedException(
                    exception_type=ExceptionType.UNMATCHED_VENDOR,
                    statement_line=line,
                    detail="Vendor reported a transaction we have no record of",
                )
            )

    return outcome
