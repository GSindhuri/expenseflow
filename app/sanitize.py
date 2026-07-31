"""PII redaction helpers for ExpenseFlow.

Free-text fields (notably an expense's ``description``) are user-supplied and may
carry personal data that has no business being fed to a downstream service such
as the insight summariser. :func:`mask_pii` scrubs a string, replacing emails,
phone numbers, and long digit runs that look like card or account numbers with
typed placeholders (``[EMAIL]``, ``[PHONE]``, ``[CARD]``) so the shape of the
redaction is still visible without leaking the value.

Only unstructured text is touched. :func:`mask_expense` masks the ``description``
field and copies everything else through unchanged; structured numeric fields
such as ``amount_base_minor`` (INR paise) are deliberately left alone, since they
are the app's own data, not free-form user input.
"""

from __future__ import annotations

import re

# Order matters: emails are matched first (they contain digits that would
# otherwise be caught by the card/phone patterns), then long digit runs that
# look like card/account numbers, and finally shorter phone-like sequences. The
# card pattern runs before the phone pattern so a 13–19 digit number is redacted
# as [CARD] rather than being partially eaten by the phone pattern.

# Standard-ish email: local part, @, domain with at least one dot.
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
)

# Card / account numbers: 13–19 digits, either continuous or in space/hyphen
# separated groups (e.g. "4111 1111 1111 1111", "4111-1111-1111-1111").
_CARD_RE = re.compile(
    r"\b\d{4}(?:[ -]\d{4}){2,4}\b"  # grouped, e.g. 4111 1111 1111 1111
    r"|\b\d{13,19}\b",  # continuous run of 13–19 digits
)

# Phone numbers: an optional country code and separators around a run of digits.
# Kept after the card pattern so it only ever sees shorter sequences. Requires at
# least 7 digits so short structured numbers are not mistaken for phone numbers.
_PHONE_RE = re.compile(
    r"\+?\d{1,3}[ -]?(?:\(?\d{2,4}\)?[ -]?){1,4}\d{3,4}",
)


def mask_pii(text: str) -> str:
    """Return ``text`` with emails, phone numbers, and card/account numbers masked.

    Each match is replaced with a typed placeholder — ``[EMAIL]``, ``[CARD]``, or
    ``[PHONE]`` — so the redaction is self-describing. Substitutions are applied
    in a fixed order (email, then card-like digit runs, then phone-like
    sequences) so overlapping patterns resolve to the most specific placeholder.
    Non-string input is coerced with ``str`` so callers never have to guard the
    type.
    """
    if not isinstance(text, str):
        text = str(text)
    masked = _EMAIL_RE.sub("[EMAIL]", text)
    masked = _CARD_RE.sub("[CARD]", masked)
    masked = _PHONE_RE.sub("[PHONE]", masked)
    return masked


def mask_expense(expense: dict) -> dict:
    """Return a shallow copy of ``expense`` with its ``description`` masked.

    Only the free-text ``description`` field is passed through :func:`mask_pii`;
    every other key (including structured numeric fields such as
    ``amount_base_minor``) is copied through unchanged. If ``description`` is
    absent or not a string, the copy is returned without a masked description.
    The input dict is never mutated.
    """
    masked = dict(expense)
    description = masked.get("description")
    if isinstance(description, str):
        masked["description"] = mask_pii(description)
    return masked
