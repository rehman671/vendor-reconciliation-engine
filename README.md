# Vendor Reconciliation Engine

Multi-vendor payment reconciliation in Django: ingest vendor settlement statements, match them against internal transactions, and emit settlement files only when every validation gate passes.

This is a reference implementation, not a product. It exists to show how I build systems where a wrong number is worse than a crash. The patterns are drawn from production finance automation work; the code, data, and vendors here are synthetic and self-contained.

## The problem it solves

Reconciliation looks like a join and isn't. Two systems agree that a transaction happened but disagree about how to write down its reference, so a naive comparison reports a break that isn't there. Meanwhile the breaks that *are* real need to stop money from moving, and the failure mode that actually hurts is not an exception, it's a run that looks clean because some lines were quietly dropped on the way in.

Three design rules follow from that:

1. **Normalize before comparing, and never in place.** `raw_reference` is stored verbatim forever. Normalization writes to a separate column, so a bad normalizer can be fixed and replayed instead of having destroyed the evidence.
2. **Refuse to guess.** When two statement lines fit one transaction equally well, the engine matches neither and raises a break. An ambiguous automatic match is worse than no match, because nobody reviews a match that looks successful.
3. **Settlement is earned, not default.** A settlement file can only be produced by a run that has already passed every gate. The emitter re-checks run state itself, so the guarantee doesn't depend on callers being careful.

## Running it

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python manage.py migrate
python manage.py seed_demo
pytest
```

No services required. SQLite and eager Celery are the defaults, so a clean checkout runs immediately. Set `POSTGRES_HOST` and `CELERY_TASK_ALWAYS_EAGER=0` for the real thing, or use Docker Compose:

```bash
cp .env.example .env
docker compose up --build
```

## What the demo shows

`seed_demo` creates five vendors, one per reference format. Two are seeded clean; three are seeded with the breaks worth demonstrating.

```
Seeding vendors and transactions
  ACME   SETTLED  matched=25  exceptions=0   All 5 gates passed
  BOLT   SETTLED  matched=25  exceptions=0   All 5 gates passed
  CIVIC  BLOCKED  matched=22  exceptions=6   3 of 5 gates failed: no_open_exceptions, control_total_agrees, no_low_confidence_matches
  DELTA  BLOCKED  matched=22  exceptions=6   3 of 5 gates failed: no_open_exceptions, control_total_agrees, no_low_confidence_matches
  ECHO   BLOCKED  matched=22  exceptions=6   3 of 5 gates failed: no_open_exceptions, control_total_agrees, no_low_confidence_matches
```

The blocked vendors each got a dropped transaction, an amount outside tolerance, a duplicated reference, an unreadable reference, and a vendor-side transaction that was never booked. None of them produced a settlement file. That is the point.

## Architecture

```
statement file
      |
      v
  ingest.py ........ header alias resolution, amount and date parsing,
      |              rejected lines recorded with reasons, never skipped
      v
 normalizers.py .... vendor spelling -> canonical TXN-00000000
      |
      v
  matching.py ...... stage 1 exact -> stage 2 normalized -> stage 3 amount+date
      |              unclaimed rows become typed exceptions
      v
 validation.py ..... five gates, all of which run
      |
      v
 settlement.py ..... emits only from a RECONCILED run
```

### Reference normalization

Each vendor writes the same reference differently. Two of these are traps:

| Vendor format | Sends | Trap |
|---|---|---|
| `PLAIN` | `TXN-00000123` | none |
| `LOWER_UNPADDED` | `txn123` | case and zero-padding |
| `SLASHED_PERIOD` | `123/2026/KHI` | "collect all digits" yields `1232026` and matches nothing |
| `EMBEDDED` | `PAYMENT FOR ORDER 99887 REF TXN-000123` | other numbers in the description; anchor on the token, not position |
| `CHECKSUMMED` | `TXN-000123-47` | the trailing pair is a checksum, not part of the reference |

Normalizers are total: unusable input returns `""` rather than raising, which routes the line to amount-and-date matching instead of killing the run.

### Matching stages

Stages run most trustworthy first, and each stage only sees what earlier stages could not claim, so a weak signal can never steal a transaction a strong signal would have matched.

| Stage | Confidence | Matches on |
|---|---|---|
| `EXACT` | 1.000 | raw references are identical |
| `NORMALIZED` | 0.950 | references agree after normalization |
| `AMOUNT_DATE` | 0.600 | no usable reference, but amount and timing fit **uniquely** |

Amount-and-date matches are recorded, then blocked from settlement by a gate. They are a review signal, not a settlement input.

### Validation gates

| Gate | Blocks settlement when |
|---|---|
| `no_open_exceptions` | any unresolved break exists |
| `control_total_agrees` | our matched total disagrees with the vendor's file footer |
| `all_lines_accounted_for` | a statement line is neither matched nor excepted |
| `no_low_confidence_matches` | anything matched on amount and date alone |
| `no_negative_amounts` | a matched transaction is zero or negative |

`all_lines_accounted_for` is the one that catches the dangerous case: a bug that drops lines makes a run look clean, because the dropped lines never became breaks either.

## Tests

41 tests, no network, no services.

```
pytest
41 passed
```

The suite covers the safety properties rather than only the happy path. The engine is allowed to fail to match; it is not allowed to match the wrong thing. Representative cases:

- `test_ambiguous_amount_date_match_refuses_to_guess`
- `test_duplicate_reference_quarantines_both_lines`
- `test_one_line_cannot_settle_two_transactions`
- `test_every_line_ends_up_matched_or_excepted`
- `test_blocked_run_produces_no_settlement_file`
- `test_settlement_cannot_be_forced_on_a_blocked_run`

A note on one of them: `_parse_datetime` originally rejected ISO 8601 timestamps carrying a timezone offset, which meant those lines were dropped at ingest and the run still reported a clean reconciliation. The tests caught it. It is exactly the failure mode `all_lines_accounted_for` was written to catch in production, so both the fix and the gate are in the repo.

## Async processing

Celery tasks in `reconciliation/tasks.py` retry on transient infrastructure faults with exponential backoff and jitter, and deliberately do **not** retry on `ValueError`. A malformed statement or a refused settlement fails identically on every attempt; retrying it only delays the alert.

`reconcile_all_pending` is the scheduled entry point for batches that have arrived but not yet been reconciled.

## Stack

Python 3.11, Django 5.0, Celery 5.4, Redis, PostgreSQL, Docker.

## License

MIT.
