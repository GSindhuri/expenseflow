# ADR 0001: Store money as integer minor units

- **Status:** Accepted
- **Date:** 2026-07-31

## Context

ExpenseFlow stores, sums, and FX-normalises monetary amounts. Binary floating
point is inexact (`0.1 + 0.2 != 0.3`) and SQLite's dynamic typing makes a `REAL`
money column easy to corrupt silently. We need a representation that is exact
under arithmetic and round-trips safely.

## Decision

Represent all money as **integers in the currency's minor unit** (paise for INR,
cents for USD) — never floats.

- Wire and storage amounts (`amount_minor`, `original_amount_minor`,
  `base_amount_minor`) are `int` / `INTEGER`, guarded by `CHECK > 0`.
- The FX rate is stored as an integer, `fx_rate_micros = rate × 1_000_000`, so
  every normalised amount is exactly reproducible.
- FX math uses `Decimal` with `ROUND_HALF_UP`; only the resulting integer minor
  amount is persisted.

## Alternatives considered

- **Float / SQL `REAL`** — rejected: not exact; error accumulates over sums and
  FX multiplication, with no DB-level guard.
- **`NUMERIC` / decimal string as the stored type** — reasonable on Postgres, but
  SQLite has no true decimal type and strings complicate `SUM`, ordering, and
  indexing. `Decimal` is kept for the *math*, just not for *storage*.

## Consequences

- **+** Exact storage and arithmetic; integers are trivially indexed, sorted,
  summed. `CHECK > 0` makes non-positive money impossible to persist.
- **−** Callers must scale (45.00 INR is `4500`); getting it wrong is an
  off-by-100 bug.
- **−** A 2-decimal minor unit is assumed. **0-decimal (JPY) and 3-decimal (KWD)
  currencies are not handled** — a known limitation, not silently supported.

See `docs/ARCHITECTURE.md` (Invariants) and `app/models.py` / `app/schemas.py`.
