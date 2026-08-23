"""Matching engine tests.

These cover the safety properties, not just the happy path. The engine is
allowed to fail to match. It is not allowed to match the wrong thing.
"""

from decimal import Decimal

from reconciliation.matching import match
from reconciliation.models import ExceptionType, MatchType, ReferenceFormat


def _exception_types(outcome):
    return sorted(e.exception_type for e in outcome.exceptions)


def test_exact_reference_match(vendor, make_transaction, make_line):
    txn = make_transaction("TXN-00000123", "100.00")
    line = make_line("TXN-00000123", "100.00")

    outcome = match(vendor, [txn], [line])

    assert len(outcome.matches) == 1
    assert outcome.matches[0].match_type == MatchType.EXACT
    assert outcome.matches[0].confidence == Decimal("1.000")
    assert outcome.exceptions == []


def test_normalized_match_across_vendor_spelling(vendor, make_transaction, make_line):
    vendor.reference_format = ReferenceFormat.SLASHED_PERIOD
    vendor.save()

    txn = make_transaction("TXN-00000123", "100.00")
    line = make_line("123/2026/KHI", "100.00")

    outcome = match(vendor, [txn], [line])

    assert len(outcome.matches) == 1
    assert outcome.matches[0].match_type == MatchType.NORMALIZED
    assert outcome.exceptions == []


def test_amount_within_tolerance_still_matches(vendor, make_transaction, make_line):
    txn = make_transaction("TXN-00000123", "100.00")
    line = make_line("TXN-00000123", "99.99")

    outcome = match(vendor, [txn], [line])

    assert len(outcome.matches) == 1
    assert outcome.matches[0].amount_delta == Decimal("0.01")


def test_amount_beyond_tolerance_becomes_exception(vendor, make_transaction, make_line):
    txn = make_transaction("TXN-00000123", "100.00")
    line = make_line("TXN-00000123", "95.00")

    outcome = match(vendor, [txn], [line])

    assert outcome.matches == []
    assert _exception_types(outcome) == [ExceptionType.AMOUNT_MISMATCH]


def test_currency_mismatch_never_matches(vendor, make_transaction, make_line):
    """Same reference, same number, different currency is not the same money."""
    txn = make_transaction("TXN-00000123", "100.00", currency="USD")
    line = make_line("TXN-00000123", "100.00", currency="EUR")

    outcome = match(vendor, [txn], [line])

    assert outcome.matches == []
    assert _exception_types(outcome) == [ExceptionType.CURRENCY_MISMATCH]


def test_duplicate_reference_quarantines_both_lines(
    vendor, make_transaction, make_line
):
    """A reference twice on one statement is a possible double payment."""
    txn = make_transaction("TXN-00000123", "100.00")
    make_line("TXN-00000123", "100.00")
    make_line("TXN-00000123", "100.00")

    outcome = match(vendor, [txn], list(vendor.statement_lines.all()))

    assert outcome.matches == []
    types = _exception_types(outcome)
    assert types.count(ExceptionType.DUPLICATE_REFERENCE) == 2


def test_ambiguous_amount_date_match_refuses_to_guess(
    vendor, make_transaction, make_line
):
    """Two equally good candidates means no match and a visible break."""
    txn = make_transaction("TXN-00000123", "100.00")
    make_line("MISC PAYMENT", "100.00")
    make_line("MISC PAYMENT", "100.00")

    outcome = match(vendor, [txn], list(vendor.statement_lines.all()))

    assert outcome.matches == []
    assert ExceptionType.UNMATCHED_INTERNAL in _exception_types(outcome)
    detail = next(
        e.detail
        for e in outcome.exceptions
        if e.exception_type == ExceptionType.UNMATCHED_INTERNAL
    )
    assert "refusing to guess" in detail


def test_unique_amount_date_match_is_allowed_but_low_confidence(
    vendor, make_transaction, make_line
):
    txn = make_transaction("TXN-00000123", "100.00")
    make_line("MISC PAYMENT", "100.00")

    outcome = match(vendor, [txn], list(vendor.statement_lines.all()))

    assert len(outcome.matches) == 1
    assert outcome.matches[0].match_type == MatchType.AMOUNT_DATE
    assert outcome.matches[0].confidence == Decimal("0.600")


def test_amount_date_match_respects_settlement_window(
    vendor, make_transaction, make_line
):
    """A line posted outside the vendor's window is not the same transaction."""
    txn = make_transaction("TXN-00000123", "100.00", offset_days=0)
    make_line("MISC PAYMENT", "100.00", offset_days=10)

    outcome = match(vendor, [txn], list(vendor.statement_lines.all()))

    assert outcome.matches == []
    assert ExceptionType.UNMATCHED_INTERNAL in _exception_types(outcome)


def test_transaction_we_have_and_vendor_does_not(vendor, make_transaction, make_line):
    txn = make_transaction("TXN-00000123", "100.00")

    outcome = match(vendor, [txn], [])

    assert _exception_types(outcome) == [ExceptionType.UNMATCHED_INTERNAL]


def test_transaction_vendor_has_and_we_do_not(vendor, make_line):
    line = make_line("TXN-00000999", "42.00")

    outcome = match(vendor, [], [line])

    assert _exception_types(outcome) == [ExceptionType.UNMATCHED_VENDOR]


def test_one_line_cannot_settle_two_transactions(vendor, make_transaction, make_line):
    """Claimed lines stay claimed, so a single payment is never counted twice."""
    first = make_transaction("TXN-00000123", "100.00")
    second = make_transaction("TXN-00000124", "100.00")
    make_line("MISC PAYMENT", "100.00")

    outcome = match(vendor, [first, second], list(vendor.statement_lines.all()))

    assert len(outcome.matches) <= 1
    matched_ids = {m.transaction.pk for m in outcome.matches}
    assert len(matched_ids) == len(outcome.matches)


def test_every_line_ends_up_matched_or_excepted(vendor, make_transaction, make_line):
    """Nothing is silently dropped. This is the invariant the gates rely on."""
    make_transaction("TXN-00000123", "100.00")
    make_transaction("TXN-00000124", "250.00")
    make_line("TXN-00000123", "100.00")
    make_line("TXN-00000999", "17.50")
    make_line("TXN-00000124", "999.00")

    lines = list(vendor.statement_lines.all())
    outcome = match(vendor, list(vendor.transactions.all()), lines)

    accounted = {id(m.statement_line) for m in outcome.matches}
    accounted |= {
        id(e.statement_line) for e in outcome.exceptions if e.statement_line is not None
    }
    assert accounted == {id(line) for line in lines}
