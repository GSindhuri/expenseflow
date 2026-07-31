"""Streamlit front-end for the ExpenseFlow API.

A thin UI over the ExpenseFlow HTTP API: submit a new expense, browse existing
expenses in a table, and generate LLM-backed spending insights. Every call goes
through ``httpx`` to the base URL in the ``API_BASE`` environment variable
(default ``http://127.0.0.1:8237``). Connection failures surface as a friendly
message instead of a stack trace.

Amounts are entered in major units (e.g. 12.50) and sent to the API as integer
minor units (paise/cents), matching the app's money convention; minor units are
formatted back to two-decimal currency for display only. Run with:
``streamlit run ui/app.py``.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import streamlit as st

API_BASE: str = os.getenv("API_BASE", "http://127.0.0.1:8237")
_TIMEOUT: float = 10.0

# Clear, human-readable labels for the lifecycle states the API returns.
_STATUS_LABELS: dict[str, str] = {
    "PENDING": "🟡 Pending",
    "APPROVED": "🟢 Approved",
    "REJECTED": "🔴 Rejected",
}


def _client() -> httpx.Client:
    """Return an httpx client bound to the configured API base URL."""
    return httpx.Client(base_url=API_BASE, timeout=_TIMEOUT)


def format_minor(minor: int, currency: str = "INR") -> str:
    """Format integer minor units as two-decimal major units (display only).

    Divides paise/cents by 100 for presentation; the value sent to the API stays
    an integer. INR is rendered with a ₹ sign, other currencies with their code.
    """
    major = minor / 100
    if currency == "INR":
        return f"₹{major:,.2f}"
    return f"{major:,.2f} {currency}"


def status_label(status: str) -> str:
    """Map a raw API status onto a clear, human-readable label."""
    return _STATUS_LABELS.get(status, status.title())


def _conn_error_message() -> str:
    """A friendly message for when the API host is unreachable."""
    return (
        f"Could not reach the ExpenseFlow API at **{API_BASE}**. "
        "Is the server running? Start it with "
        "`python -m uvicorn app.main:app --reload --port 8237`, "
        "or set `API_BASE` to the right host."
    )


def _http_error_message(resp: httpx.Response) -> str:
    """Turn a non-2xx response into a readable message, using ``detail`` if present."""
    try:
        detail = resp.json().get("detail")
    except Exception:  # response body was not JSON
        detail = None
    if detail:
        return f"API returned {resp.status_code}: {detail}"
    return f"API returned {resp.status_code}."


def api_get(path: str) -> tuple[bool, Any]:
    """GET ``path``; return ``(ok, payload_or_error_message)`` without raising."""
    try:
        with _client() as client:
            resp = client.get(path)
    except httpx.RequestError:
        return False, _conn_error_message()
    if resp.is_success:
        return True, resp.json()
    return False, _http_error_message(resp)


def api_post(path: str, json: dict[str, Any]) -> tuple[bool, Any]:
    """POST ``json`` to ``path``; return ``(ok, payload_or_error_message)``."""
    try:
        with _client() as client:
            resp = client.post(path, json=json)
    except httpx.RequestError:
        return False, _conn_error_message()
    if resp.is_success:
        return True, resp.json()
    return False, _http_error_message(resp)


def render_submit_form() -> None:
    """Render the new-expense form; POST to ``/expenses`` with an in-flight lock.

    Submission runs in three phases across reruns so the button can show as
    disabled while the request is in flight: phase 1 captures the payload and
    flips ``submitting`` on, phase 2 performs the POST with the button rendered
    disabled, phase 3 reports the outcome once with the button re-enabled.
    """
    st.subheader("Submit an expense")
    submitting: bool = st.session_state.get("submitting", False)

    with st.form("submit_expense", clear_on_submit=True):
        amount = st.number_input(
            "Amount", min_value=0.01, step=1.0, value=1.0, format="%.2f"
        )
        currency = st.text_input("Currency (ISO-4217)", value="INR", max_chars=3)
        category = st.text_input("Category", value="travel")
        submitted_by = st.text_input("Submitted by", value="")
        description = st.text_area("Description", value="")
        clicked = st.form_submit_button("Submit expense", disabled=submitting)

    # Phase 1 — capture inputs and flip to in-flight, then rerun so the button
    # re-renders disabled and the request runs behind it.
    if clicked and not submitting:
        st.session_state.pending_payload = {
            "description": description,
            "amount_minor": int(round(amount * 100)),  # major -> minor units
            "currency": currency.strip().upper(),
            "category": category,
            "submitted_by": submitted_by,
        }
        st.session_state.submitting = True
        st.session_state.pop("last_submit", None)
        st.rerun()

    # Phase 2 — button is disabled this run; perform the POST, then release.
    if submitting:
        ok, result = api_post("/expenses", st.session_state.get("pending_payload", {}))
        st.session_state.last_submit = (ok, result)
        st.session_state.submitting = False
        st.session_state.pop("pending_payload", None)
        st.rerun()

    # Phase 3 — show the most recent outcome once, with the button live again.
    last = st.session_state.pop("last_submit", None)
    if last is not None:
        ok, result = last
        if ok:
            st.success(
                f"Created expense #{result['id']} — {status_label(result['status'])}."
            )
        else:
            st.error(result)


def render_expense_table() -> None:
    """Fetch ``/expenses`` and render the results as a table."""
    st.subheader("Existing expenses")
    st.button("Refresh list")  # a click reruns the script, re-fetching below

    ok, result = api_get("/expenses")
    if not ok:
        st.error(result)
        return
    if not result:
        st.info("No expenses yet. Submit one above.")
        return

    rows = [
        {
            "ID": e["id"],
            "Description": e["description"],
            "Amount": format_minor(e["amount_minor"], e["currency"]),
            "Base (INR)": format_minor(e["amount_base_minor"], "INR"),
            "Category": e["category"],
            "Submitted by": e["submitted_by"],
            "Status": status_label(e["status"]),
            "Created": e["created_at"],
        }
        for e in result
    ]
    st.dataframe(rows, width="stretch", hide_index=True)


def render_insights() -> None:
    """Render the 'Generate insights' button and show the summary + three bullets."""
    st.subheader("Spending insights")
    if not st.button("Generate insights"):
        return

    ok, result = api_get("/reports/insights")
    if not ok:
        st.error(result)
        return

    insight = result.get("insight", {})
    st.write(insight.get("summary", "No summary available."))
    for bullet in insight.get("bullets", []):
        st.markdown(f"- {bullet}")


def main() -> None:
    """Compose the three sections into a single-page Streamlit app."""
    st.set_page_config(page_title="ExpenseFlow", page_icon="💸")
    st.title("💸 ExpenseFlow")
    st.caption(f"Submit, review, and get insights on expenses · API: {API_BASE}")

    render_submit_form()
    st.divider()
    render_expense_table()
    st.divider()
    render_insights()


main()
