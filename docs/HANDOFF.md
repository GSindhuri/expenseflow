# ExpenseFlow — Handoff

Handoff notes for whoever runs, deploys, or extends this service next. This
describes the code **as it actually is today**, and calls out where it diverges
from the aspirational design in `docs/ARCHITECTURE.md`.

Status: **proof of concept.** Not production-hardened. Read the
[Deployment engineer notes](#deployment-engineer-notes) before shipping.

---

## 1. What it does

An expense submission and approval API. One journey:

**submit → normalise to base currency (INR) → approve / reject.**

It also exposes an LLM-backed spending-insights report.

- Submit an expense in any ISO-4217 currency; it is stored `PENDING`.
- Amounts are integer **minor units** (paise / cents) end to end — never floats.
  See [ADR 0001](adr/0001-money-as-integer-minor-units.md).
- Each expense is normalised to **INR** on write, with the FX rate, its source,
  and its observation time persisted for reproducibility.
- Approve or reject a pending expense (idempotent-safe: a second decision `409`s).
- List / fetch expenses; get the N most recent; get spending insights.
- Free-text descriptions are PII-masked in every response and before any text
  reaches the LLM.

---

## 2. How it works

### Request flow

```
client ──HTTP──▶ FastAPI (app/main.py)
                   ├─ router: /expenses/*   (app/routes.py)
                   ├─ router: /reports/*    (app/routes.py)
                   └─ /health
                        │
                        ▼
                 get_db() session  (app/db.py)  ──▶  SQLite  expenseflow.db
```

- **`app/main.py`** — builds the FastAPI app. A `lifespan` handler calls
  `init_db()` on startup to create tables. Mounts the expenses and reports
  routers and a `/health` probe.
- **`app/db.py`** — single SQLAlchemy engine + `SessionLocal` factory. Reads
  `DATABASE_URL` from the environment (default `sqlite:///expenseflow.db`). On
  every SQLite connection it sets `PRAGMA journal_mode=WAL` and
  `PRAGMA foreign_keys=ON`. `get_db()` is the per-request session dependency.
- **`app/models.py`** — ORM models `Expense` and `FxRate`. Domain invariants are
  enforced at the DB level with `CHECK` constraints (positive amount, 3-char
  currency, status ∈ {PENDING, APPROVED, REJECTED}, fx source ∈ {LIVE, CACHED,
  IDENTITY}) plus indexes on `status` and `category`.
- **`app/schemas.py`** — Pydantic v2 wire contracts (`ExpenseCreate`,
  `ExpenseOut`, `DecisionIn`). Currency is upper-cased and validated to a
  3-letter ASCII code; `amount_minor` must be `> 0`.
- **`app/routes.py`** — the HTTP handlers, plus the mapping between the wire
  shape (`amount_minor` / `currency`) and the storage shape
  (`original_amount_minor` / `original_currency` + `base_amount_minor` + FX
  provenance).
- **`app/sanitize.py`** — `mask_pii` / `mask_expense`: regex redaction of emails,
  phones, and card/account-like digit runs to `[EMAIL]` / `[PHONE]` / `[CARD]`.
- **`app/insights.py`** — best-effort spending summary via the Anthropic Messages
  API.

### Money & FX

Money is stored as integer minor units. Each expense keeps both the **original**
amount/currency (as submitted, for audit) and the **base** amount in INR paise.
The FX rate is persisted as `fx_rate_micros` (`rate × 1_000_000`, an integer) so
every base amount is exactly reproducible.

> ⚠️ **FX is not implemented yet.** `docs/ARCHITECTURE.md` describes a full rate
> ladder (identity → live httpx call → cached → fail-closed `503`) backed by an
> `app/fx.py` and an `app/config.py`. **Those files do not exist.** Today
> `create_expense` in `app/routes.py` always applies an **identity rate of 1.0**:
> `base_amount_minor = amount_minor`, `fx_rate_source = "IDENTITY"`, marked with
> a `TODO(fx)`. So a `USD` expense is currently stored with an INR base equal to
> its USD cents — **numerically wrong for any non-INR currency.** The `fx_rates`
> table exists but is never read or written.

### The decision guard

Approve/reject is a single conditional UPDATE guarded on `status = 'PENDING'`:

```sql
UPDATE expenses SET status=?, decided_at=?, decision_note=?
WHERE id=? AND status='PENDING'
```

`rowcount == 0` means the row is missing (`404`) or already decided (`409`). Under
SQLite's single-writer locking, two concurrent decisions cannot both win.

### Spending insights (`/reports/insights`)

Loads every expense, reduces each to `amount_base_minor` / `category` / `status`,
masks PII, and sends them as an inert JSON array inside `<expense_data>` tags to
the Anthropic Messages API (model `claude-sonnet-4-6`, `max_tokens=256`). The
system prompt declares that block untrusted, so a hostile `description` cannot
hijack the summariser. The call is **best-effort**: it retries once and, on any
API/network/parse/shape failure (including a missing API key), returns a safe
fallback object. The endpoint always responds `200`.

---

## 3. Endpoints (as implemented)

| Method | Path | Body | Success | Errors |
|---|---|---|---|---|
| `GET`  | `/health` | — | `200 {"status":"ok"}` | — |
| `POST` | `/expenses` | `ExpenseCreate` | `201` `ExpenseOut` | `422` |
| `GET`  | `/expenses` | query `?status=`, `?category=` | `200` `[ExpenseOut]` | — |
| `GET`  | `/expenses/{id}` | — | `200` `ExpenseOut` | `404` |
| `GET`  | `/expenses/recent/{n}` | — | `200` `[ExpenseOut]` | — |
| `POST` | `/expenses/{id}/approve` | `DecisionIn` (optional) | `200` `ExpenseOut` | `404`, `409` |
| `POST` | `/expenses/{id}/reject` | `DecisionIn` (optional) | `200` `ExpenseOut` | `404`, `409` |
| `GET`  | `/reports/insights` | — | `200 {"insight": {...}}` | — |

`ExpenseOut.description` is PII-masked. `amount_base_minor` is INR paise (identity
copy today). Full field reference is in `README.md`. Interactive docs at `/docs`.

---

## 4. Deployment engineer notes

**What you need to know before running this anywhere real.**

### Configuration (environment / `.env`, loaded via python-dotenv)

| Var | Required | Default | Used by |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | for insights only | — | `app/insights.py` |
| `DATABASE_URL` | no | `sqlite:///expenseflow.db` | `app/db.py` |

Missing `ANTHROPIC_API_KEY` does not break the app — only `/reports/insights`
degrades to its fallback.

### Run

```bash
python -m uvicorn app.main:app --reload      # dev
python -m uvicorn app.main:app --host 0.0.0.0 --port 8010   # no --reload in prod
```

Tables are auto-created on startup via `init_db()`; there are **no migrations**
(Alembic is not set up). Schema changes to an existing DB must be handled by hand.

### 🔴 Must-fix before production

1. **A live API key is committed in `.env` in the repo.** Rotate it immediately
   and purge it from git history. Add `.env` to `.gitignore` (it currently is
   not). Never ship the committed key.
2. **FX conversion is a stub.** Non-INR expenses are stored with a numerically
   wrong INR base (identity rate). Do not trust `amount_base_minor` for anything
   but INR until `TODO(fx)` in `app/routes.py` is implemented.
3. **Debug logging leaks payloads.** `app/insights.py` logs the full expense
   payload sent to the LLM at `WARNING` level (marked `TEMPORARY`). Remove before
   prod so records don't land in logs.

### 🟠 Operational constraints

- **SQLite, single file, single writer.** Fine for a PoC; it does not scale to
  concurrent writers or horizontal replicas. For real load, move `DATABASE_URL`
  to Postgres (the code is DB-agnostic via SQLAlchemy; the SQLite-only PRAGMA
  block in `db.py` no-ops for non-SQLite URLs).
- **State lives in `expenseflow.db` + its `-wal`/`-shm` sidecars** in the process
  working directory. Persist and back up all three (or the DB directory). A
  container with an ephemeral filesystem loses all data on restart — mount a
  volume.
- **No auth, no rate limiting, no CORS config.** `submitted_by` is a free-text,
  unverified string. Put this behind a gateway that handles authn/authz.
- **Outbound dependency:** `/reports/insights` calls `api.anthropic.com`. Egress
  must be allowed, or expect the fallback response (and per-call latency/cost).
- **No pinned dependency file.** There is no `requirements.txt`/`pyproject.toml`;
  pin from the versions in `README.md` (or `pip freeze`) before deploying.
- Runtime is Python 3.10 in the dev venv (CLAUDE.md targets 3.12); pick one and
  pin it in your build image.

### Verify a deploy

```bash
curl -s localhost:8010/health                        # {"status":"ok"}
curl -s -XPOST localhost:8010/expenses -H 'content-type: application/json' \
  -d '{"description":"lunch","amount_minor":25000,"currency":"INR","category":"meals","submitted_by":"ops"}'
python -m pytest -q                                  # tests (see tests/test_api.py)
```

---

## 5. Known gaps / next steps

- Implement the FX rate ladder (`app/fx.py`, `app/config.py`) per
  `docs/ARCHITECTURE.md`; wire it into `create_expense`; populate/read `fx_rates`.
- Remove the temporary payload log in `app/insights.py`.
- Rotate the leaked key; add `.env` to `.gitignore`; move secrets to a real store.
- Add migrations (Alembic) and a pinned dependency manifest.
- 0-decimal currencies (e.g. JPY) are not handled — see ADR 0001.
