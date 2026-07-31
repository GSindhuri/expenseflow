"""API tests for ExpenseFlow driven through FastAPI's ``TestClient``.

Each test runs against a **fresh temporary SQLite database**: a per-test file
engine is created, the schema is built on it, and ``app.db.get_db`` is overridden
so the app talks to that throwaway DB instead of the on-disk ``expenseflow.db``.
No network, no shared state between tests.

Only the double-approve/409 transition and the read/write happy paths are
covered here — the auth (401) and FX-fallback paths are intentionally omitted
because those features are not implemented in the app yet (see ARCHITECTURE.md
§4: FX resolves LIVE→CACHED→503, and there is no request authentication layer).
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.models  # noqa: F401  (registers ORM models on Base.metadata)
from app.db import Base, get_db
from app.main import app


def _valid_expense(**overrides: object) -> dict[str, object]:
    """A minimal valid ``POST /expenses`` body; INR keeps FX on the identity path."""
    body: dict[str, object] = {
        "description": "Team lunch",
        "amount_minor": 12_50,
        "currency": "INR",
        "category": "meals",
        "submitted_by": "alice",
    }
    body.update(overrides)
    return body


@pytest.fixture()
def client(tmp_path) -> Iterator[TestClient]:
    """Yield a ``TestClient`` wired to a fresh temporary SQLite DB per test.

    A file-backed SQLite engine is created under pytest's ``tmp_path``, the full
    schema is created on it, and ``get_db`` is overridden to hand out sessions
    bound to that engine. The override is cleared and the engine disposed on
    teardown, so tests never touch the real ``expenseflow.db`` or each other.
    """
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True
    )

    def _override_get_db() -> Iterator[Session]:
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    # No ``with`` block: we build the schema ourselves and must not trigger the
    # lifespan's init_db(), which would create tables in the real DATABASE_URL.
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_create_returns_pending_with_id(client: TestClient) -> None:
    """POST /expenses stores the expense PENDING and returns a generated id."""
    resp = client.post("/expenses", json=_valid_expense())

    assert resp.status_code == 201
    body = resp.json()
    assert isinstance(body["id"], int)
    assert body["status"] == "PENDING"
    assert body["amount_minor"] == 12_50
    assert body["amount_base_minor"] == 12_50  # identity conversion for INR


def test_list_filters_by_status(client: TestClient) -> None:
    """GET /expenses?status= returns only expenses in the requested state."""
    pending_id = client.post("/expenses", json=_valid_expense()).json()["id"]
    to_approve_id = client.post("/expenses", json=_valid_expense()).json()["id"]
    assert client.post(f"/expenses/{to_approve_id}/approve").status_code == 200

    pending = client.get("/expenses", params={"status": "PENDING"}).json()
    approved = client.get("/expenses", params={"status": "APPROVED"}).json()

    assert [e["id"] for e in pending] == [pending_id]
    assert [e["id"] for e in approved] == [to_approve_id]


def test_get_missing_id_is_404(client: TestClient) -> None:
    """GET /expenses/{id} for an unknown id is a 404."""
    resp = client.get("/expenses/999999")

    assert resp.status_code == 404


def test_approve_flips_status(client: TestClient) -> None:
    """Approving a PENDING expense returns 200 and moves it to APPROVED."""
    expense_id = client.post("/expenses", json=_valid_expense()).json()["id"]

    resp = client.post(f"/expenses/{expense_id}/approve")

    assert resp.status_code == 200
    assert resp.json()["status"] == "APPROVED"


def test_approving_already_approved_is_conflict(client: TestClient) -> None:
    """A second decision on a decided expense is a 409 (ARCHITECTURE.md §4)."""
    expense_id = client.post("/expenses", json=_valid_expense()).json()["id"]
    assert client.post(f"/expenses/{expense_id}/approve").status_code == 200

    resp = client.post(f"/expenses/{expense_id}/approve")

    assert resp.status_code == 409
