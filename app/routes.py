"""HTTP handlers for ExpenseFlow.

Exposes the expense submission + approval journey as an ``APIRouter``. The API
speaks ``amount_minor``/``currency`` (per ``docs/ARCHITECTURE.md``); the ORM
stores those as ``original_amount_minor``/``original_currency`` plus the
normalised ``base_amount_minor`` and FX provenance, so this module owns the
mapping between the two shapes.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status as http_status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db import get_db
from app.insights import generate_insight
from app.models import Expense
from app.sanitize import mask_pii
from app.schemas import DecisionIn, ExpenseCreate, ExpenseOut

router = APIRouter(prefix="/expenses", tags=["expenses"])
reports_router = APIRouter(prefix="/reports", tags=["reports"])


def _utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def _to_out(expense: Expense) -> ExpenseOut:
    """Map an ``Expense`` ORM row onto the API's ``ExpenseOut`` shape.

    The free-text ``description`` is run through ``mask_pii`` so emails, phone
    numbers, and card/account-like digit runs are redacted in every API
    response. Structured numeric fields (e.g. ``amount_base_minor``) are passed
    through untouched.
    """
    return ExpenseOut(
        id=expense.id,
        description=mask_pii(expense.description) if expense.description else expense.description,
        amount_minor=expense.original_amount_minor,
        currency=expense.original_currency,
        category=expense.category,
        submitted_by=expense.submitted_by,
        amount_base_minor=expense.base_amount_minor,
        status=expense.status,
        created_at=expense.created_at,
    )


def _get_or_404(db: Session, expense_id: int) -> Expense:
    """Fetch an expense by id or raise ``404``."""
    expense = db.get(Expense, expense_id)
    if expense is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"expense {expense_id} not found",
        )
    return expense


def _decide(db: Session, expense_id: int, new_status: str, note: str | None) -> Expense:
    """Atomically move an expense PENDING -> ``new_status``.

    The transition is a single conditional UPDATE guarded on ``status =
    'PENDING'`` so two concurrent decisions cannot both win. ``rowcount == 0``
    means the row is either missing (``404``) or already decided (``409``).
    """
    result = db.execute(
        update(Expense)
        .where(Expense.id == expense_id, Expense.status == "PENDING")
        .values(status=new_status, decided_at=_utcnow(), decision_note=note)
    )
    db.commit()

    if result.rowcount == 0:
        expense = db.get(Expense, expense_id)
        if expense is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"expense {expense_id} not found",
            )
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=f"expense {expense_id} is {expense.status}, not PENDING",
        )

    return _get_or_404(db, expense_id)


@router.post("", response_model=ExpenseOut, status_code=http_status.HTTP_201_CREATED)
def create_expense(payload: ExpenseCreate, db: Session = Depends(get_db)) -> ExpenseOut:
    """Submit a new expense; it is stored PENDING, normalised to base currency.

    The submitted ``amount_minor``/``currency`` are kept verbatim as the
    original amount. ``base_amount_minor`` is the amount normalised to INR
    paise; for now it is a 1:1 identity copy pending the FX client.
    """
    # TODO(fx): normalise to INR via app.fx — resolve rate (identity/live/cached),
    # compute base_amount_minor with Decimal rounding, and record fx_rate_micros
    # / fx_rate_source / fx_rate_as_of. Until then, assume identity (rate 1.0).
    expense = Expense(
        description=payload.description,
        category=payload.category,
        submitted_by=payload.submitted_by,
        original_amount_minor=payload.amount_minor,
        original_currency=payload.currency,
        base_amount_minor=payload.amount_minor,  # TODO(fx): replace with converted amount
        fx_rate_micros=1_000_000,
        fx_rate_source="IDENTITY",
        fx_rate_as_of=_utcnow(),
    )
    db.add(expense)
    db.commit()
    db.refresh(expense)
    return _to_out(expense)


@router.get("", response_model=list[ExpenseOut])
def list_expenses(
    db: Session = Depends(get_db),
    status: str | None = Query(default=None, description="Filter by lifecycle status."),
    category: str | None = Query(default=None, description="Filter by category."),
) -> list[ExpenseOut]:
    """List expenses, newest first, optionally filtered by status and category."""
    stmt = select(Expense)
    if status is not None:
        stmt = stmt.where(Expense.status == status)
    if category is not None:
        stmt = stmt.where(Expense.category == category)
    stmt = stmt.order_by(Expense.created_at.desc(), Expense.id.desc())
    return [_to_out(e) for e in db.execute(stmt).scalars().all()]


@router.get("/{expense_id}", response_model=ExpenseOut)
def get_expense(expense_id: int, db: Session = Depends(get_db)) -> ExpenseOut:
    """Fetch a single expense by id, or ``404`` if it does not exist."""
    return _to_out(_get_or_404(db, expense_id))


@router.post("/{expense_id}/approve", response_model=ExpenseOut)
def approve_expense(
    expense_id: int,
    payload: DecisionIn | None = Body(default=None),
    db: Session = Depends(get_db),
) -> ExpenseOut:
    """Approve a PENDING expense. ``404`` if missing, ``409`` if already decided."""
    note = payload.note if payload is not None else None
    return _to_out(_decide(db, expense_id, "APPROVED", note))


@router.post("/{expense_id}/reject", response_model=ExpenseOut)
def reject_expense(
    expense_id: int,
    payload: DecisionIn | None = Body(default=None),
    db: Session = Depends(get_db),
) -> ExpenseOut:
    """Reject a PENDING expense. ``404`` if missing, ``409`` if already decided."""
    note = payload.note if payload is not None else None
    return _to_out(_decide(db, expense_id, "REJECTED", note))


@reports_router.get("/insights")
def spending_insights(db: Session = Depends(get_db)) -> dict[str, dict]:
    """Summarise all expenses into a few short LLM-generated spending insights.

    Loads every expense, reduces each to the fields the insight model reads
    (``amount_base_minor``, ``category``, ``status``), and delegates to
    ``generate_insight``. That call is best-effort and never raises — on any
    API/network failure it returns a safe fallback string — so this endpoint
    always responds ``200`` with ``{"insight": ...}``.
    """
    expenses = db.execute(select(Expense)).scalars().all()
    rows = [
        {
            "amount_base_minor": e.base_amount_minor,
            "category": e.category,
            "status": e.status,
        }
        for e in expenses
    ]
    return {"insight": generate_insight(rows)}

@router.get("/recent/{n}", response_model=list[ExpenseOut])
def recent_expenses(n: int, db: Session = Depends(get_db)) -> list[ExpenseOut]:
    """Return the ``n`` most recent expenses, newest first."""
    stmt = (
        select(Expense)
        .order_by(Expense.created_at.desc(), Expense.id.desc())
        .limit(n)
    )
    return [_to_out(e) for e in db.execute(stmt).scalars().all()]
