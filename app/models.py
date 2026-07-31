"""SQLAlchemy ORM models for ExpenseFlow.

The schema mirrors ``docs/ARCHITECTURE.md``. Money is stored as integer minor
units (INR paise for the normalised amount); the FX rate is persisted as an
integer (rate x 1_000_000) so every base amount is exactly reproducible.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

# Allowed lifecycle states. A decision is only legal from PENDING; the
# transition guard and the CHECK constraint below both rely on this set.
EXPENSE_STATUSES: tuple[str, ...] = ("PENDING", "APPROVED", "REJECTED")

# Allowed provenance for the FX rate used to normalise to base currency.
FX_RATE_SOURCES: tuple[str, ...] = ("LIVE", "CACHED", "IDENTITY")


def _utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp for column defaults."""
    return datetime.now(timezone.utc)


def _in_clause(values: tuple[str, ...]) -> str:
    """Render a SQL ``IN (...)`` list of single-quoted literals."""
    return ", ".join(f"'{v}'" for v in values)


class Expense(Base):
    """A submitted expense, normalised to base currency (INR) on write."""

    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    description: Mapped[str] = mapped_column(Text, nullable=False)

    # Free-text expense category, e.g. "travel". Supplied by the submitter.
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    # Identifier of who submitted the expense (e.g. a username/email).
    submitted_by: Mapped[str] = mapped_column(String(128), nullable=False)

    # Amount exactly as submitted, in minor units of ``original_currency``.
    original_amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    # ISO-4217 code the expense was submitted in (e.g. "USD").
    original_currency: Mapped[str] = mapped_column(String(3), nullable=False)

    # Amount normalised to INR paise. NOT NULL: a half-normalised expense
    # must never be persistable.
    base_amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)

    # FX rate used, as rate x 1_000_000 (integer, never float). Identity = 1_000_000.
    fx_rate_micros: Mapped[int] = mapped_column(Integer, nullable=False)
    # How the rate was obtained: LIVE | CACHED | IDENTITY.
    fx_rate_source: Mapped[str] = mapped_column(String(8), nullable=False)
    # ISO-8601 UTC instant the rate was observed (surfaces stale conversions).
    fx_rate_as_of: Mapped[datetime] = mapped_column(nullable=False)

    # Lifecycle: PENDING | APPROVED | REJECTED, defaulting to PENDING.
    status: Mapped[str] = mapped_column(
        String(8), nullable=False, default="PENDING", server_default="PENDING"
    )

    # Optional reason recorded on approve/reject.
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Set on submit (UTC). server_default keeps rows sane on raw inserts too.
    created_at: Mapped[datetime] = mapped_column(
        nullable=False, default=_utcnow, server_default=func.now()
    )
    # Set on the approve/reject transition; NULL while PENDING.
    decided_at: Mapped[datetime | None] = mapped_column(nullable=True)

    __table_args__ = (
        # Enforce domain invariants at the DB level, not just in Python.
        CheckConstraint(
            "original_amount_minor > 0", name="ck_expenses_original_amount_positive"
        ),
        CheckConstraint("length(original_currency) = 3", name="ck_expenses_currency_len"),
        CheckConstraint(
            f"status IN ({_in_clause(EXPENSE_STATUSES)})", name="ck_expenses_status"
        ),
        CheckConstraint(
            f"fx_rate_source IN ({_in_clause(FX_RATE_SOURCES)})",
            name="ck_expenses_fx_rate_source",
        ),
        # List/filter queries hit status and category; index both.
        Index("ix_expenses_status", "status"),
        Index("ix_expenses_category", "category"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<Expense id={self.id} status={self.status!r} "
            f"base_amount_minor={self.base_amount_minor} "
            f"currency={self.original_currency!r}>"
        )


class FxRate(Base):
    """Last-good FX rate per non-INR currency (base is always INR).

    Powers the "stale but usable" fallback when the live FX call fails.
    """

    __tablename__ = "fx_rates"

    quote_currency: Mapped[str] = mapped_column(String(3), primary_key=True)
    rate_micros: Mapped[int] = mapped_column(Integer, nullable=False)
    as_of: Mapped[datetime] = mapped_column(nullable=False)

    __table_args__ = (
        CheckConstraint("length(quote_currency) = 3", name="ck_fx_rates_currency_len"),
        CheckConstraint("rate_micros > 0", name="ck_fx_rates_rate_positive"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<FxRate quote_currency={self.quote_currency!r} "
            f"rate_micros={self.rate_micros}>"
        )
