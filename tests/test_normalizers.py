"""Normalizer tests.

The cases that matter are the traps: vendor formats where a naive "extract the
digits" implementation produces a plausible but wrong reference. Those are the
ones that cause silent unmatched transactions in production.
"""

import pytest

from reconciliation.models import ReferenceFormat
from reconciliation.normalizers import normalize, normalize_internal

CANONICAL = "TXN-00000123"


@pytest.mark.parametrize(
    "raw,fmt",
    [
        ("TXN-00000123", ReferenceFormat.PLAIN),
        ("TXN-123", ReferenceFormat.PLAIN),
        ("txn123", ReferenceFormat.LOWER_UNPADDED),
        ("TXN 123", ReferenceFormat.LOWER_UNPADDED),
        ("txn_123", ReferenceFormat.LOWER_UNPADDED),
    ],
)
def test_simple_formats_reach_canonical(raw, fmt):
    assert normalize(raw, fmt) == CANONICAL


def test_slashed_period_ignores_period_and_branch_segments():
    """``123/2026/KHI`` is transaction 123, not transaction 1232026.

    A normalizer that collects every digit in the string produces a reference
    that matches nothing, and the transaction silently becomes an unexplained
    break.
    """
    assert normalize("123/2026/KHI", ReferenceFormat.SLASHED_PERIOD) == CANONICAL


def test_embedded_anchors_on_token_not_position():
    """Free-text descriptions contain other numbers. Anchor on the TXN token."""
    raw = "PAYMENT FOR ORDER 99887 REF TXN-000123 THANK YOU 2026"
    assert normalize(raw, ReferenceFormat.EMBEDDED) == CANONICAL


def test_checksummed_strips_trailing_check_digits():
    assert normalize("TXN-000123-47", ReferenceFormat.CHECKSUMMED) == CANONICAL


def test_checksummed_does_not_eat_the_reference_itself():
    """A short reference must not be mistaken for a checksum suffix."""
    assert normalize("TXN-123-7", ReferenceFormat.CHECKSUMMED) == CANONICAL


@pytest.mark.parametrize("fmt", list(ReferenceFormat.values))
def test_unusable_input_returns_empty_never_raises(fmt):
    """Garbage routes to amount-and-date matching instead of killing the run."""
    for raw in ["", "   ", "N/A", "???", "MISC PAYMENT"]:
        assert normalize(raw, fmt) == ""


def test_unknown_format_falls_back_to_plain():
    assert normalize("TXN-000123", "not-a-real-format") == CANONICAL


def test_internal_and_vendor_references_share_one_space():
    """The whole point: both sides normalize to the same string."""
    ours = normalize_internal("TXN-123")
    theirs = normalize("123/2026/KHI", ReferenceFormat.SLASHED_PERIOD)
    assert ours == theirs == CANONICAL
