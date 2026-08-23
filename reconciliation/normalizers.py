"""Reference normalization.

This module exists because of a specific class of bug: two systems agree on a
transaction, but disagree on how to write down its reference. Compare the raw
strings and the transaction looks missing. It is not missing. It is spelled
differently.

Every vendor gets a normalizer that maps their spelling back to our canonical
form, ``TXN-<8 digits>``. Normalizers must be total (never raise) and pure, so
that a bad line degrades into an unmatched exception rather than killing the run.
"""

from __future__ import annotations

import re
from typing import Callable, Dict, Optional

from .models import ReferenceFormat

CANONICAL_WIDTH = 8
CANONICAL_PREFIX = "TXN-"

_DIGITS = re.compile(r"\d+")
# Matches TXN-123, txn123, TXN 123, TXN_123 in any case.
_LOOSE_TOKEN = re.compile(r"txn[\s_\-]?(\d+)", re.IGNORECASE)


def canonical(digits: str) -> str:
    """Render a digit string in our canonical reference form."""
    return f"{CANONICAL_PREFIX}{digits.zfill(CANONICAL_WIDTH)}"


def _plain(raw: str) -> Optional[str]:
    """``TXN-00000123`` or ``TXN-123``. Already close to canonical."""
    match = _LOOSE_TOKEN.search(raw)
    return canonical(match.group(1)) if match else None


def _lower_unpadded(raw: str) -> Optional[str]:
    """``txn123``. Same as plain once case and padding stop mattering."""
    return _plain(raw)


def _slashed_period(raw: str) -> Optional[str]:
    """``123/2026/KHI``. Leading segment is the reference, rest is bookkeeping.

    The trap: the period and branch segments are also digits, so a naive
    "grab all the digits" normalizer produces ``1232026`` and matches nothing.
    """
    head = raw.split("/", 1)[0].strip()
    match = _DIGITS.search(head)
    return canonical(match.group(0)) if match else None


def _embedded(raw: str) -> Optional[str]:
    """``PAYMENT FOR ORDER TXN-000123 THANK YOU``. Reference buried in prose.

    The trap: the description often contains other numbers (order ids, dates).
    Anchor on the ``TXN`` token rather than on position.
    """
    match = _LOOSE_TOKEN.search(raw)
    if match:
        return canonical(match.group(1))
    return None


def _checksummed(raw: str) -> Optional[str]:
    """``TXN-000123-47``. Trailing pair is a checksum, not part of the reference.

    We deliberately do not verify the checksum here. Normalization answers
    "which transaction is this", validation answers "is it correct". Mixing the
    two means a vendor changing their checksum algorithm silently drops
    transactions instead of raising a visible break.
    """
    stripped = re.sub(r"-\d{1,3}$", "", raw.strip())
    return _plain(stripped)


NORMALIZERS: Dict[str, Callable[[str], Optional[str]]] = {
    ReferenceFormat.PLAIN: _plain,
    ReferenceFormat.LOWER_UNPADDED: _lower_unpadded,
    ReferenceFormat.SLASHED_PERIOD: _slashed_period,
    ReferenceFormat.EMBEDDED: _embedded,
    ReferenceFormat.CHECKSUMMED: _checksummed,
}


def normalize(raw_reference: str, reference_format: str) -> str:
    """Normalize one vendor reference. Returns "" when nothing usable is found.

    An empty result is meaningful: it routes the line to amount-and-date
    matching instead of dropping it, and if that also fails the line surfaces
    as an exception with its raw text intact.
    """
    if not raw_reference:
        return ""
    normalizer = NORMALIZERS.get(reference_format, _plain)
    try:
        return normalizer(raw_reference) or ""
    except Exception:  # noqa: BLE001 - a bad line must not kill the run
        return ""


def normalize_internal(reference: str) -> str:
    """Normalize one of our own references into the same canonical space."""
    return normalize(reference, ReferenceFormat.PLAIN)
