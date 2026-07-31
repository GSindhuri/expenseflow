"""Pydantic v2 request/response models for ExpenseFlow.

These are the API's wire contracts, distinct from the SQLAlchemy ORM models in
``app.models``. Amounts cross the wire as integer minor units (paise / cents),
never float, matching the storage convention. Currencies are ISO-4217 3-letter
codes, normalised to upper case on input.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Reusable constrained type: a strictly positive amount in minor units.
AmountMinor = Annotated[int, Field(gt=0, description="Amount in integer minor units (paise/cents); must be positive.")]


class ExpenseCreate(BaseModel):
    """Payload for submitting a new expense.

    ``amount_minor`` is the amount in the minor units of ``currency`` (e.g.
    cents for USD). Normalisation to base currency happens server-side, so no
    base amount is accepted here.
    """

    description: str = Field(min_length=1, description="Human-readable purpose of the expense.")
    amount_minor: AmountMinor
    currency: str = Field(description="ISO-4217 3-letter currency code, e.g. 'USD'.")
    category: str = Field(min_length=1, description="Expense category, e.g. 'travel'.")
    submitted_by: str = Field(min_length=1, description="Identifier of the submitter.")

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        """Normalise to upper case and require exactly three ASCII letters."""
        normalised = value.strip().upper()
        if len(normalised) != 3 or not normalised.isalpha() or not normalised.isascii():
            raise ValueError("currency must be a 3-letter ISO-4217 code")
        return normalised


class ExpenseOut(BaseModel):
    """Full representation of a stored expense returned by the API.

    ``amount_base_minor`` is the amount normalised to the base currency (INR
    paise) at submission time. ``status`` reflects the approval lifecycle.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    description: str
    amount_minor: int
    currency: str
    category: str
    submitted_by: str
    amount_base_minor: int
    status: str
    created_at: datetime


class DecisionIn(BaseModel):
    """Optional payload for an approve/reject decision."""

    note: str | None = Field(
        default=None, description="Optional reason recorded on the decision."
    )
