"""Validation for shipment forms. Pure functions: no database and no web framework."""

import re
import uuid
from dataclasses import dataclass

TRACKING_NUMBER = re.compile(r"[A-Z0-9-]{4,40}")
NOTE_MAX = 500


@dataclass(frozen=True)
class ShipmentInput:
    """Cleaned, valid values for a new shipment."""

    tracking_number: str
    consignee: str
    destination: str
    note: str | None


def clean_note(note: str) -> tuple[str | None, str | None]:
    """Return (cleaned note or None, error message or None)."""
    cleaned = note.strip()
    if len(cleaned) > NOTE_MAX:
        return None, f"Use {NOTE_MAX} characters or fewer."
    return cleaned or None, None


@dataclass(frozen=True)
class EditInput:
    """Cleaned, valid values for an edit of a shipment's details."""

    consignee: str
    destination: str
    reason: str


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def _clean_details(consignee: str, destination: str, errors: dict[str, str]) -> tuple[str, str]:
    """Clean the consignee and destination; add any problems to `errors`."""
    consignee_clean = _clean_text(consignee)
    destination_clean = _clean_text(destination)
    if not consignee_clean:
        errors["consignee"] = "Enter who the shipment is for."
    elif len(consignee_clean) > 120:
        errors["consignee"] = "Use 120 characters or fewer."
    if not destination_clean:
        errors["destination"] = "Enter where the shipment is going."
    elif len(destination_clean) > 200:
        errors["destination"] = "Use 200 characters or fewer."
    return consignee_clean, destination_clean


def parse_shipment_form(
    tracking_number: str, consignee: str, destination: str, note: str
) -> tuple[ShipmentInput | None, dict[str, str]]:
    """Clean the form; return (input, {}) when valid or (None, field errors) when not."""
    tracking = tracking_number.strip().upper()
    note_clean, note_error = clean_note(note)

    errors: dict[str, str] = {}
    if not TRACKING_NUMBER.fullmatch(tracking):
        errors["tracking_number"] = "Use 4 to 40 letters, numbers or dashes."
    consignee_clean, destination_clean = _clean_details(consignee, destination, errors)
    if note_error:
        errors["note"] = note_error

    if errors:
        return None, errors
    return ShipmentInput(tracking, consignee_clean, destination_clean, note_clean), {}


def parse_edit_form(
    consignee: str, destination: str, reason: str
) -> tuple[EditInput | None, dict[str, str]]:
    """Clean the edit form; the reason is required. Same rules as receiving for the details."""
    errors: dict[str, str] = {}
    consignee_clean, destination_clean = _clean_details(consignee, destination, errors)
    reason_clean, reason_error = clean_note(reason)
    if reason_error:
        errors["reason"] = reason_error
    elif reason_clean is None:
        errors["reason"] = "Enter why you are changing the details."
    if errors or reason_clean is None:
        return None, errors
    return EditInput(consignee_clean, destination_clean, reason_clean), {}


def parse_uuid(value: str) -> uuid.UUID | None:
    """A form's id field: None when it is empty or not an id."""
    try:
        return uuid.UUID(value.strip())
    except ValueError:
        return None
