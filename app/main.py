"""FastAPI application entry point for ExpenseFlow.

Wires the app together: creates the schema on startup (lifespan), mounts the
expenses router, and exposes a ``/health`` probe. Run with
``python -m uvicorn app.main:app --reload``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.db import init_db
from app.routes import reports_router, router as expenses_router


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create database tables before the app starts serving requests."""
    init_db()
    yield


app = FastAPI(
    title="ExpenseFlow API",
    description="Submit, normalise, and approve/reject expenses (PoC).",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(expenses_router)
app.include_router(reports_router)


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    """Liveness probe used by the verification steps and orchestration."""
    return {"status": "ok"}
