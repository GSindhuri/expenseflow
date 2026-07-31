# ExpenseFlow API

A small expense submission and approval API. **Proof of concept, not production.**

One user journey: submit an expense, normalise it to a base currency (INR), and
approve or reject it. It also exposes an LLM-backed spending-insights endpoint.

## What it does

- **Submit** an expense in any ISO-4217 currency. Amounts are handled as integer
  minor units (paise / cents) — never floats.
- **Normalise to base currency (INR)** on write. Each row records the FX rate
  used (as `rate × 1_000_000`), its source, and when it was observed.
  > Note: live FX conversion is not wired up yet. Every expense is currently
  > normalised at an identity rate of `1.0` (`fx_rate_source = "IDENTITY"`), so
  > `amount_base_minor` equals the submitted `amount_minor`. See the `TODO(fx)`
  > in `app/routes.py`.
- **List / fetch** expenses, newest first, with optional status/category filters.
- **Approve / reject** a pending expense. The transition is a single guarded
  `UPDATE` (`status = 'PENDING'`), so two concurrent decisions cannot both win —
  a second decision returns `409`.
- **PII redaction**: free-text `description` is scrubbed (`[EMAIL]`, `[PHONE]`,
  `[CARD]`) in every API response and before any text is sent to the LLM.
- **Spending insights**: summarises all expenses via the Anthropic Messages API.
  Best-effort — it never raises and falls back to a safe default on any failure.

## Stack

- Python 3.12 (developed/tested on 3.10; type hints assume 3.10+)
- FastAPI + Uvicorn
- SQLAlchemy 2.x ORM on SQLite (file: `expenseflow.db`)
- Pydantic v2 for request/response models
- httpx for the (planned) external FX call
- anthropic SDK for spending insights
- python-dotenv for configuration
- pytest for tests

Layout:

```
app/
  main.py       FastAPI app, lifespan (creates tables), /health
  db.py         engine, session factory, Base, get_db, init_db
  models.py     SQLAlchemy ORM models (Expense, FxRate)
  schemas.py    Pydantic request/response models
  routes.py     HTTP handlers (expenses + reports routers)
  insights.py   LLM-backed spending insights (Anthropic)
  sanitize.py   PII masking helpers
tests/
  test_api.py
```

## Setup (Windows)

From the project root in PowerShell or Command Prompt:

```bat
:: 1. Create a virtual environment
python -m venv .venv

:: 2. Activate it
::    PowerShell:
.venv\Scripts\Activate.ps1
::    Command Prompt (cmd.exe):
.venv\Scripts\activate.bat

:: 3. Upgrade pip and install dependencies
python -m pip install --upgrade pip
pip install fastapi==0.140.7 "uvicorn==0.51.0" sqlalchemy==2.0.51 ^
    pydantic==2.13.4 httpx==0.28.1 python-dotenv==1.2.2 ^
    anthropic==0.120.2 pytest==9.1.1
```

> The project has no `requirements.txt` yet. The versions above are the ones the
> code was developed against (`pip freeze`). To pin your own, run
> `pip freeze > requirements.txt` after installing, then
> `pip install -r requirements.txt` on future machines.

If PowerShell blocks the activation script, allow it for the current session:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
```

## Configure `.env`

Create a `.env` file in the project root:

```ini
# Required for the /reports/insights endpoint (Anthropic Messages API).
ANTHROPIC_API_KEY=sk-ant-your-key-here

# Optional. Defaults to the on-disk SQLite PoC database.
# Point elsewhere (e.g. in-memory for tests) without code changes.
DATABASE_URL=sqlite:///expenseflow.db
```

- `ANTHROPIC_API_KEY` — read by `app/insights.py`. Without it, `/reports/insights`
  still responds `200` but returns the safe fallback insight.
- `DATABASE_URL` — read by `app/db.py`; defaults to `sqlite:///expenseflow.db`.

Secrets are read from the environment via python-dotenv and are never hardcoded.
**Do not commit `.env`** — add it to `.gitignore`.

## Run the server

```bat
python -m uvicorn app.main:app --reload
```

The app creates its tables on startup (SQLite WAL mode, foreign keys enforced).
By default it serves on `http://127.0.0.1:8000`. To use a different port:

```bat
python -m uvicorn app.main:app --reload --port 8010
```

Interactive API docs are then available at:

- Swagger UI: `http://127.0.0.1:8000/docs`
- ReDoc: `http://127.0.0.1:8000/redoc`

## Run the tests

```bat
python -m pytest -q
```

---

## Endpoint reference

Base currency is **INR**. All monetary fields are integer **minor units** (paise
for INR, cents for USD, etc.).

### Data shapes

**`ExpenseCreate`** (request body for submit):

| Field          | Type   | Rules                                              |
| -------------- | ------ | -------------------------------------------------- |
| `description`  | string | non-empty                                          |
| `amount_minor` | int    | `> 0`; amount in minor units of `currency`         |
| `currency`     | string | ISO-4217 3-letter code; upper-cased on input       |
| `category`     | string | non-empty, e.g. `"travel"`                         |
| `submitted_by` | string | non-empty; identifier of the submitter             |

**`ExpenseOut`** (response for every expense endpoint):

| Field               | Type     | Notes                                                     |
| ------------------- | -------- | --------------------------------------------------------- |
| `id`                | int      |                                                           |
| `description`       | string   | PII-masked (`[EMAIL]`/`[PHONE]`/`[CARD]`)                 |
| `amount_minor`      | int      | original submitted amount, in `currency` minor units      |
| `currency`          | string   | original ISO-4217 currency                                |
| `category`          | string   |                                                           |
| `submitted_by`      | string   |                                                           |
| `amount_base_minor` | int      | amount normalised to INR paise (identity for now)         |
| `status`            | string   | `PENDING` \| `APPROVED` \| `REJECTED`                     |
| `created_at`        | datetime | UTC, ISO-8601                                             |

**`DecisionIn`** (optional body for approve/reject):

| Field  | Type          | Notes                                    |
| ------ | ------------- | ---------------------------------------- |
| `note` | string / null | optional reason recorded on the decision |

---

### `GET /health`

Liveness probe.

- **200** → `{"status": "ok"}`

---

### `POST /expenses`

Submit a new expense. Stored as `PENDING` and normalised to base currency.

- **Body**: `ExpenseCreate`
- **201** → `ExpenseOut`
- **422** → validation error (e.g. `amount_minor <= 0`, bad currency code)

```bash
curl -X POST http://127.0.0.1:8000/expenses \
  -H "Content-Type: application/json" \
  -d '{"description":"Taxi to airport","amount_minor":45000,"currency":"INR","category":"travel","submitted_by":"asha"}'
```

---

### `GET /expenses`

List expenses, newest first.

- **Query params** (both optional):
  - `status` — filter by lifecycle status (`PENDING` | `APPROVED` | `REJECTED`)
  - `category` — filter by category
- **200** → `[ExpenseOut, ...]`

```bash
curl "http://127.0.0.1:8000/expenses?status=PENDING&category=travel"
```

---

### `GET /expenses/{expense_id}`

Fetch a single expense.

- **200** → `ExpenseOut`
- **404** → expense not found

---

### `GET /expenses/recent/{n}`

Return the `n` most recent expenses, newest first.

- **200** → `[ExpenseOut, ...]` (at most `n` items)

```bash
curl http://127.0.0.1:8000/expenses/recent/5
```

---

### `POST /expenses/{expense_id}/approve`

Approve a `PENDING` expense.

- **Body**: `DecisionIn` (optional)
- **200** → `ExpenseOut` (now `APPROVED`)
- **404** → expense not found
- **409** → expense is not `PENDING` (already decided)

```bash
curl -X POST http://127.0.0.1:8000/expenses/1/approve \
  -H "Content-Type: application/json" -d '{"note":"ok"}'
```

---

### `POST /expenses/{expense_id}/reject`

Reject a `PENDING` expense.

- **Body**: `DecisionIn` (optional)
- **200** → `ExpenseOut` (now `REJECTED`)
- **404** → expense not found
- **409** → expense is not `PENDING` (already decided)

---

### `GET /reports/insights`

Summarise all expenses into short LLM-generated spending insights. Expense text
is PII-masked before being sent to the model, and all records are passed as inert
data (guarded against prompt injection). Best-effort: always returns `200`.

- **200** → `{"insight": {"summary": string, "bullets": [string, string, string]}}`

On empty data or any API/network/parse failure, returns a safe fallback object in
the same shape.
