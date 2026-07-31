# ExpenseFlow — Production Gap Analysis

An audit of the current code against a production bar. ExpenseFlow is a declared
proof of concept; this document is the list of what stands between it and running
in production with real expense data.

- **Blocking** = must be fixed before any production traffic / real data.
- **Deferrable** = real gap, acceptable to ship without at first, track and fix.
- Effort estimates are rough engineering time for one developer, excluding review
  and infra provisioning.

**Audited against commit state on 2026-07-31.** Summary: **7 blocking**,
**5 deferrable**. The single most urgent item is the live API key committed to
git (§1).

| # | Area | Gap | Class | Effort |
|---|------|-----|-------|--------|
| 1 | Auth & key rotation | No authn/authz; live key committed to git | **Blocking** | 3–5 d |
| 2 | Input validation | Solid at the edge; a few unbounded fields | Deferrable | 0.5 d |
| 3 | Rate limiting | None | **Blocking** | 1–2 d |
| 4 | Observability & logging | No structured logs/metrics/tracing; payload leak | **Blocking** | 2–4 d |
| 5 | Error handling | No global handler; FX identity stub returns wrong data | **Blocking** | 1–2 d |
| 6 | DB migrations & pooling | SQLite, `create_all`, no migrations | **Blocking** | 2–3 d |
| 7 | Secrets management | Secrets in committed `.env`; no store | **Blocking** | 1 d |
| 8 | Tests & coverage | 5 happy-path tests; no auth/PII/insights/negative | Deferrable | 2–3 d |
| 9 | Deployment & health | No container/pipeline; shallow health check; DB in git | **Blocking** | 2–3 d |
| 10 | Data privacy | PII masking exists but leaks via logs; no retention | Deferrable | 2–4 d |

---

## 1. Authentication & key rotation — **Blocking**

**Gap.** There is no authentication or authorization anywhere. Every endpoint is
open; anyone who can reach the port can submit, list, read, approve, and reject
expenses. `submitted_by` is a free-text, unverified string (`app/schemas.py`), so
there is no notion of "who" and no separation between a submitter and an approver
— a caller can approve their own expense. The test suite explicitly notes the
401 path is omitted "because those features are not implemented"
(`tests/test_api.py`).

Separately, the **only** key in play — `ANTHROPIC_API_KEY` — is committed live in
`.env` (tracked in git). There is no rotation mechanism, no expiry, no per-caller
credentials.

**Fix.** Add an auth layer (API gateway / OAuth2 bearer / JWT via a FastAPI
dependency), model submitter vs. approver roles, and enforce that an approver is
not the submitter. Rotate the leaked Anthropic key now and move it to a secrets
store (see §7). Establish a rotation cadence.

**Effort.** 3–5 days (auth + role model + tests). Key rotation itself: ~1 hour,
do it today.

---

## 2. Input validation — **Deferrable**

**Gap.** The edge is actually good: Pydantic v2 enforces `amount_minor > 0`,
non-empty strings, and a normalised 3-letter ASCII currency
(`app/schemas.py`), and the DB backs this with `CHECK` constraints
(`app/models.py`). Remaining gaps are narrow:

- `description`, `category`, `submitted_by`, and `note` have **no maximum
  length** — a client can post multi-MB strings (storage/DoS vector, ties to §3).
- `currency` is validated as *well-formed*, not as a *known* ISO-4217 code
  (`"ZZZ"` passes).
- `recent/{n}` accepts any `n` with no upper bound — `GET /expenses/recent/1e9`
  attempts to load everything.
- No request body size limit at the app layer.

**Fix.** Add `max_length` to string fields, a `le=` cap on `n`, an allow-list of
supported currencies, and a body-size limit (often best at the proxy).

**Effort.** ~0.5 day.

---

## 3. Rate limiting — **Blocking**

**Gap.** None. No per-IP or per-principal throttling. `/reports/insights` fans
out to a **paid** external LLM API on every call with no cap, so an unauthenticated
loop is both a cost-amplification and a denial-of-wallet attack. Combined with the
unbounded fields (§2) and single-writer SQLite (§6), the service is trivially
DoS-able.

**Fix.** Rate-limit at the gateway/reverse proxy (preferred) or in-app
(`slowapi`/Redis token bucket). Give the LLM endpoint a much tighter budget and
consider caching/precomputing insights.

**Effort.** 1–2 days (in-app + Redis); less if the platform gateway provides it.

---

## 4. Observability & logging — **Blocking**

**Gap.**

- **No structured logging.** Only `app/insights.py` logs at all; the rest of the
  app is silent. No request/response logging, no correlation/request IDs, no
  access log configuration.
- **No metrics** (latency, error rate, throughput) and **no tracing**.
- **Active data leak:** `app/insights.py:151` logs the *full expense payload sent
  to the LLM* at `WARNING`, marked `TEMPORARY … Remove this line`. This writes
  expense data (post-mask, but still business data) into logs on every insight
  call — a privacy regression (see §10) that must go before production.

**Fix.** Remove the temporary log line. Add structured JSON logging with request
IDs, wire up metrics (Prometheus/OTel) and tracing, and set explicit log levels
that never emit record contents. Ship logs to a real aggregator.

**Effort.** 2–4 days (remove leak: minutes; full stack: the rest).

---

## 5. Error handling — **Blocking**

**Gap.**

- **No global exception handler.** Unhandled errors fall back to FastAPI's
  default 500, which in debug can expose internals; there is no consistent error
  envelope across the API.
- **Correctness masquerading as success:** `create_expense` (`app/routes.py`)
  applies an **identity FX rate of 1.0** to every currency (the `TODO(fx)`), so a
  non-INR expense returns `201` with an INR `base_amount_minor` that is simply
  wrong. The documented fail-closed `503` ladder in `ARCHITECTURE.md` §4 is not
  implemented. Returning confidently-wrong money is worse than erroring.
- The `_decide` 404/409 logic is correct and atomic — that part is good.
- `generate_insight` swallows *all* exceptions (`except Exception`) by design;
  acceptable for a best-effort feature, but it means real failures are invisible
  without the logging in §4.

**Fix.** Implement the FX ladder (or hard-reject non-INR until it exists) so base
amounts are never silently wrong. Add app-wide exception handlers with a stable
error schema. Ensure debug tracebacks are disabled in prod.

**Effort.** 1–2 days (excludes the full FX client build itself; see HANDOFF §5).

---

## 6. Database migrations & pooling — **Blocking**

**Gap.**

- **SQLite** (`sqlite:///expenseflow.db`) is the backend. It is single-writer and
  file-local — it does not support concurrent writers or horizontal scaling.
- **No migrations.** Schema is created at startup via `Base.metadata.create_all`
  (`init_db` in `app/db.py`), which never alters existing tables. Any schema
  change to a populated DB must be done by hand; there is no Alembic.
- **No real connection pooling.** SQLite uses SQLAlchemy's default; there is no
  tuned pool because there is no networked DB to pool against.
- WAL and `foreign_keys=ON` pragmas are set correctly per-connection — good, but
  SQLite-specific.

**Fix.** Move to Postgres via `DATABASE_URL` (the code is already DB-agnostic
through SQLAlchemy; the SQLite pragma block no-ops elsewhere). Introduce Alembic
and a baseline migration. Configure `pool_size`/`max_overflow`/`pool_pre_ping`.

**Effort.** 2–3 days (Postgres + Alembic baseline + pool tuning + test wiring).

---

## 7. Secrets management — **Blocking**

**Gap.** `.env` is **committed to git** and contains a live `ANTHROPIC_API_KEY`.
There is no secrets store, no `.gitignore` (the repo has none), and the key is
loaded via `python-dotenv` from that tracked file. The key is also present in git
*history*, so deleting the file is insufficient.

**Fix.** Rotate the key immediately. Add a `.gitignore` (`.env`, `*.db*`,
`.venv/`). Remove `.env` from the working tree and purge it from history
(`git filter-repo` / BFG). Move secrets to a managed store (Vault / cloud secrets
manager / platform env injection); keep only a committed `.env.example` with
placeholders.

**Effort.** ~1 day (rotation + history purge + store wiring). Rotation itself is
immediate.

---

## 8. Tests & coverage — **Deferrable**

**Gap.** `tests/test_api.py` has **5 tests**, all through `TestClient` against a
fresh temp SQLite DB (nice isolation). They cover the create → list-filter →
get-404 → approve → double-approve-409 happy paths. Not covered:

- Validation/negative paths (bad currency, non-positive amount, over-long fields).
- PII masking (`app/sanitize.py`) — zero tests, despite being a privacy control.
- Insights (`app/insights.py`) — the LLM call, fallback, and prompt-injection
  guard are untested.
- Auth and FX — legitimately absent because the features don't exist yet.
- No coverage measurement, no concurrency test for the decision race.

**Fix.** Add negative-path, sanitize, and insights (mocked client) tests; add
`pytest-cov` with a threshold in CI. Expand alongside the auth/FX features as
they land.

**Effort.** 2–3 days for meaningful coverage of existing behaviour.

---

## 9. Deployment & health checks — **Blocking**

**Gap.**

- **No deployment artefacts:** no Dockerfile, no compose/manifests, no CI/CD
  pipeline, no pinned dependency file (`requirements.txt`/`pyproject.toml` absent
  — versions live only in `README.md`).
- **State committed to git:** `expenseflow.db`, `-wal`, `-shm`, and the entire
  `.venv/` are tracked. This bloats the repo, leaks data, and makes builds
  non-reproducible.
- **Shallow health check:** `/health` returns a static `{"status":"ok"}` and does
  not check DB connectivity, so it reports healthy even if the database is
  unreachable. No readiness/liveness distinction.
- Run command uses `--reload` (dev only); no documented production server config
  (workers, host binding, process manager).

**Fix.** Add a pinned dependency manifest, a Dockerfile, and a CI pipeline
(lint/test/build). Add a readiness probe that runs `SELECT 1`. Stop tracking
`*.db*` and `.venv/` (ties to §7's `.gitignore`). Document a prod launch
(gunicorn/uvicorn workers, no reload, `--host 0.0.0.0`, external volume for data).

**Effort.** 2–3 days.

---

## 10. Data privacy (expense data) — **Deferrable**

**Gap.** Expense records are personal/financial data (who spent, on what, how
much). Current posture is mixed:

- **Good:** `app/sanitize.py` masks emails/phones/card-like runs to
  `[EMAIL]`/`[PHONE]`/`[CARD]` in every API response and before text is sent to
  the LLM; the LLM only receives `amount_base_minor`/`category`/`status` wrapped
  as untrusted data with an injection guard (`app/insights.py`).
- **Leak:** the temporary payload log (§4) writes expense data to logs.
- **Weak masking:** regex PII redaction is best-effort — it will miss names,
  addresses, and free-form sensitive text a user types into `description`.
- **No data governance:** no retention/deletion policy, no encryption-at-rest
  (SQLite file is plaintext on disk), no access audit trail, no data-subject
  (GDPR/DSAR) handling, and expense data is sent to a third-party LLM provider
  with no documented DPA/consent.

**Fix.** Remove the log leak (§4). Encrypt data at rest (or use a managed DB with
encryption). Define retention/deletion and an audit log of who viewed/decided
what. Review and document the third-party LLM data flow (make insights
opt-in/configurable). Treat regex masking as defence-in-depth, not the primary
control.

**Effort.** 2–4 days for policy + technical controls (excludes any legal review).

---

## Recommended order

1. **Today:** rotate the Anthropic key; add `.gitignore`; delete the temp log
   line (§1, §4, §7).
2. **Before any real data:** secrets purge from history, auth + roles, FX
   correctness (reject or convert), Postgres + migrations, rate limiting, deeper
   health check, deployment artefacts (§1, §3, §5, §6, §7, §9).
3. **Fast-follow:** observability stack, test coverage, privacy governance
   (§4, §8, §10).
