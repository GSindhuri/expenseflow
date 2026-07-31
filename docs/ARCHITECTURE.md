# ExpenseFlow — Architecture

A PoC expense submission + approval API (FastAPI + SQLAlchemy on SQLite).
One journey: **submit → normalise to base currency (INR) → approve/reject.**

## Invariants
- Money is stored as **integer minor units** (paise/cents), never float.
- Every stored expense is **already normalised to INR** (base currency).
- FX conversion math uses `Decimal`; the rate is persisted so every base amount is reproducible.
- Secrets/config come from environment via `python-dotenv`.

---

## 1) Schema

### Table `expenses`
| Column | Type | Null | Why it exists |
|---|---|---|---|
| `id` | INTEGER PRIMARY KEY | no | Surrogate key (SQLite rowid). |
| `description` | TEXT | no | What the expense is for. |
| `original_amount_minor` | INTEGER | no | Amount **as submitted**, minor units of the original currency. Kept for audit. `CHECK > 0`. |
| `original_currency` | TEXT | no | ISO-4217 code as submitted (e.g. `USD`). `CHECK length = 3`. |
| `base_amount_minor` | INTEGER | **no** | Amount normalised to **INR paise**. `NOT NULL` makes an un-normalised expense impossible to persist. |
| `fx_rate_micros` | INTEGER | no | Rate used, stored as `rate × 1_000_000` (integer). Identity = `1_000_000`. |
| `fx_rate_source` | TEXT | no | `LIVE` \| `CACHED` \| `IDENTITY` — how the rate was obtained. `CHECK IN (...)`. |
| `fx_rate_as_of` | TEXT | no | ISO-8601 UTC timestamp the rate was observed. Surfaces stale conversions. |
| `status` | TEXT | no | `PENDING` \| `APPROVED` \| `REJECTED`, default `PENDING`. `CHECK IN (...)`. |
| `decision_note` | TEXT | yes | Optional reason on approve/reject. |
| `created_at` | TEXT | no | ISO-8601 UTC, set on submit. |
| `decided_at` | TEXT | yes | ISO-8601 UTC, set on the decision; null while PENDING. |

Typing: money → `INTEGER` (never `REAL`); timestamps → `TEXT` ISO-8601 UTC. Index on `status` for list filtering.

### Table `fx_rates` (last-good rate cache)
| Column | Type | Null | Why |
|---|---|---|---|
| `quote_currency` | TEXT PRIMARY KEY | no | Non-INR currency (base is always INR). |
| `rate_micros` | INTEGER | no | Last successfully fetched rate × 1e6. |
| `as_of` | TEXT | no | When it was fetched. Powers the "stale but usable" fallback. |

---

## 2) Endpoints

Amount input = integer `amount_minor` + `currency`. Decisions are action sub-resources.

| Method | Path | Request body | Success | Errors |
|---|---|---|---|---|
| `POST` | `/expenses` | `{description, amount_minor:int, currency:str}` | `201` full expense (`base_amount_minor`, `fx_rate_*`, `status=PENDING`) | `422` bad input; `503` no rate obtainable |
| `GET` | `/expenses/{id}` | — | `200` expense | `404` |
| `GET` | `/expenses` | query `?status=` (optional) | `200` list | — |
| `POST` | `/expenses/{id}/approve` | `{note?:str}` | `200` updated expense | `404`; `409` if not PENDING |
| `POST` | `/expenses/{id}/reject` | `{note?:str}` | `200` updated expense | `404`; `409` if not PENDING |
| `GET` | `/health` | — | `200 {"status":"ok"}` | — |

`ExpenseOut` (the full row) is returned for every read/write so the client always sees the normalised amount and rate provenance.

---

## 3) File layout

- `app/main.py` — FastAPI app, lifespan startup (create tables), router include, `/health`.
- `app/db.py` — engine (`check_same_thread=False`, WAL pragma), `SessionLocal`, `Base`, `get_db`.
- `app/models.py` — SQLAlchemy `Expense` + `FxRate` models, CHECK constraints, `status` index.
- `app/schemas.py` — pydantic v2: `ExpenseCreate`, `ExpenseOut`, `DecisionIn`, status enum.
- `app/routes.py` — `APIRouter` handlers + atomic state-transition helper.
- `app/fx.py` — httpx FX client: INR identity short-circuit, timeout + one retry, `Decimal` conversion + rounding, reads/writes the `fx_rates` cache. *(Addition beyond the 5 files in `CLAUDE.md`; adds no new endpoint.)*
- `app/config.py` — settings via `python-dotenv` (FX base URL, timeouts, DB URL). *(Addition; no secrets in code.)*
- `tests/` — pytest; FX stubbed for deterministic conversion, plus the 409 and 503 paths.

---

## 4) Edge-case decisions

### FX API down at submit → what happens to `base_amount_minor`
`base_amount_minor` is `NOT NULL`, so a half-normalised expense can never be stored.
The rate resolves through a ladder:
1. **Identity** — `currency == INR` → rate `1_000_000`, source `IDENTITY`, no network call.
2. **Live** — httpx call, short timeout + one retry → source `LIVE`; on success update the `fx_rates` cache.
3. **Cached** — live call fails → last-good `fx_rates` row → source `CACHED`, `fx_rate_as_of` = the old timestamp (visibly stale).
4. **Fail closed** — no cache either → **`503`**, nothing persisted.

Base is therefore always a real, attributable number, or the write is rejected — never null, zero, or a silent guess.

### Re-approving / double-decision race → an approved expense cannot be approved again
A decision is legal only from `PENDING`, enforced atomically:
`UPDATE expenses SET status=?, decided_at=?, decision_note=? WHERE id=? AND status='PENDING'`.
`rowcount == 0` → row missing (`404`) or already decided (`409 Conflict`, current status in the body).
Two concurrent approvals are safe under SQLite's single-writer locking — exactly one wins, the other gets `409`.

### Rounding / precision
All arithmetic uses `Decimal`. `base_minor = round(original_minor × rate, ROUND_HALF_UP)`, computed from the stored `fx_rate_micros` so it is exactly reproducible. Assumes a 2-dp minor-unit exponent; 0-dp currencies (e.g. JPY) are a known limitation to handle explicitly rather than silently.

---

## Verification
1. **Run:** `python -m uvicorn app.main:app --reload`.
2. **Happy path:** `POST /expenses` (USD) → `201` with INR-paise `base_amount_minor`, `fx_rate_source=LIVE`.
3. **Identity:** submit in `INR` → `fx_rate_source=IDENTITY`, `base == original`.
4. **Fail closed:** dead FX URL + empty cache → `POST /expenses` returns `503`, no row. Seed a cache row → `201` with `fx_rate_source=CACHED`.
5. **No double-approve:** `approve` → `200`; repeat → `409`; `reject` same id → `409`.
6. **Tests:** `python -m pytest -q` with FX stubbed — covers rounding, the 503 fail-closed path, and the 409 transition guard.
