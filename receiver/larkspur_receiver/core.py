"""Turns one queue message into the company's record of a shipment event (ADR-0014).

The sync worker on the site delivers each event at least once and Azure Storage Queues do not
keep order (ADR-0009), so processing must be safe to repeat and must not let an older event
overwrite a newer one:

- **shipmentevents:** one row per event, keyed by site and event_id. The table refuses a second
  insert of the same key, so a repeat is recognised and counted, never stored twice.
- **shipments:** the latest known state of each shipment. An event changes it only if it is
  newer (occurred_at, then event_id as a tie-break), and the write is conditional on the row's
  ETag, so two copies of the receiver can't overwrite each other.

Both steps run for every message, repeats included: if a first attempt stored the event but
failed before updating the shipment, the retry finishes the job.

Three event types arrive: `shipment.received`, `shipment.status_changed`, and
`shipment.details_changed` (a supervisor corrected the consignee or destination; the status stays
the same, so from_status equals to_status). Every event carries the shipment's full details, so
each one simply brings the shipments row up to date.

Nothing here talks to Azure; `Store` is implemented by `larkspur_receiver.tables`.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

SCHEMA_VERSION = 1
RECEIVED = "shipment.received"
STATUS_CHANGED = "shipment.status_changed"
DETAILS_CHANGED = "shipment.details_changed"
EVENT_TYPES = (RECEIVED, STATUS_CHANGED, DETAILS_CHANGED)
SITES = ("larkspur-dev", "larkspur-prod")
# The shipment's details that a message carries and the shipments table keeps.
SHIPMENT_FIELDS = (
    "tracking_number",
    "consignee",
    "destination",
    "customer",
    "receiving_dock",
    "bin",
    "dock_door",
    "carrier",
)
MAX_WRITE_ATTEMPTS = 5

ShipmentOutcome = Literal["created", "updated", "older-ignored", "already-applied"]


class BadMessage(Exception):
    """The message can never be processed (malformed, or on the wrong queue).

    The function lets it fail, so after five tries Azure Functions moves it to the poison queue
    for a person to look at, instead of losing it.
    """


class WriteConflict(Exception):
    """The shipment row kept changing under us; the queue will retry the whole message."""


@dataclass(frozen=True)
class Event:
    site: str
    event_id: str
    event_type: str
    occurred_at: datetime
    shipment_id: str
    shipment: dict[str, str | None]
    from_status: str | None
    to_status: str
    actor: str | None
    raw: dict[str, Any]


class Store(Protocol):
    def add_event(self, event: Event) -> bool:
        """Store the event; False when this site already has a row with this event_id."""

    def get_shipment(self, site: str, shipment_id: str) -> tuple[dict[str, Any], str] | None:
        """The shipment row and its ETag, or None."""

    def create_shipment(self, site: str, shipment_id: str, row: dict[str, Any]) -> bool:
        """Create the row; False when it already exists (another copy created it first)."""

    def replace_shipment(self, site: str, shipment_id: str, row: dict[str, Any], etag: str) -> bool:
        """Replace the row only if its ETag is unchanged; False when it changed."""


@dataclass(frozen=True)
class Result:
    event: Event
    duplicate: bool
    shipment: ShipmentOutcome


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BadMessage(f"{name} is missing or not text")
    return value


def _optional_text(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BadMessage(f"{name} is not text")
    return value


def _uuid(value: object, name: str) -> str:
    try:
        return str(uuid.UUID(_text(value, name)))
    except ValueError:
        raise BadMessage(f"{name} is not a UUID") from None


def _time(value: object) -> datetime:
    try:
        moment = datetime.fromisoformat(_text(value, "occurred_at"))
    except ValueError:
        raise BadMessage("occurred_at is not an ISO 8601 time") from None
    if moment.tzinfo is None:
        raise BadMessage("occurred_at has no time zone")
    return moment.astimezone(UTC)


def parse(body: str, expected_site: str) -> Event:
    """The event inside a queue message, after checking its shape and where it came from.

    `expected_site` is the site whose queue the message was read from; a message naming another
    site is refused, so one environment's events can never land in the other's records.
    """
    try:
        message = json.loads(body)
    except ValueError:
        raise BadMessage("not JSON") from None
    if not isinstance(message, dict):
        raise BadMessage("not a JSON object")
    if message.get("schema") != SCHEMA_VERSION:
        raise BadMessage(f"unknown schema {message.get('schema')!r}")
    site = _text(message.get("site"), "site")
    if site != expected_site:
        raise BadMessage(f"site {site!r} on the queue for {expected_site!r}")
    event = message.get("event")
    if not isinstance(event, dict):
        raise BadMessage("event is missing")
    event_type = _text(event.get("event_type"), "event_type")
    if event_type not in EVENT_TYPES:
        raise BadMessage(f"unknown event_type {event_type!r}")
    shipment = event.get("shipment")
    if not isinstance(shipment, dict):
        raise BadMessage("shipment is missing")
    from_status = _optional_text(event.get("from_status"), "from_status")
    if (event_type == RECEIVED) != (from_status is None):
        raise BadMessage("from_status does not match event_type")
    to_status = _text(event.get("to_status"), "to_status")
    if event_type == DETAILS_CHANGED and from_status != to_status:
        raise BadMessage("a details change must keep the status")
    details = {
        name: _optional_text(shipment.get(name), f"shipment.{name}") for name in SHIPMENT_FIELDS
    }
    details["tracking_number"] = _text(shipment.get("tracking_number"), "shipment.tracking_number")
    return Event(
        site=site,
        event_id=_uuid(event.get("event_id"), "event_id"),
        event_type=event_type,
        occurred_at=_time(event.get("occurred_at")),
        shipment_id=_uuid(shipment.get("id"), "shipment.id"),
        shipment=details,
        from_status=from_status,
        to_status=to_status,
        actor=_optional_text(event.get("actor"), "actor"),
        raw=event,
    )


def shipment_row(event: Event) -> dict[str, Any]:
    """The shipments row as of this event."""
    return {
        **event.shipment,
        "status": event.to_status,
        "last_event_id": event.event_id,
        "last_event_type": event.event_type,
        "last_event_at": event.occurred_at,
    }


def _order(occurred_at: datetime, event_id: str) -> tuple[datetime, str]:
    return occurred_at, event_id


def _compare(event: Event, row: dict[str, Any]) -> ShipmentOutcome | None:
    """None when the event is newer than the row; otherwise why it changes nothing."""
    last_id = str(row.get("last_event_id", ""))
    if last_id == event.event_id:
        return "already-applied"
    last_at = row.get("last_event_at")
    if isinstance(last_at, datetime):
        last_at = last_at.astimezone(UTC)
        if _order(event.occurred_at, event.event_id) <= _order(last_at, last_id):
            return "older-ignored"
    return None


def apply_to_shipment(store: Store, event: Event) -> ShipmentOutcome:
    """Bring the shipments row up to this event, unless it already reflects a newer one."""
    row = shipment_row(event)
    for _ in range(MAX_WRITE_ATTEMPTS):
        current = store.get_shipment(event.site, event.shipment_id)
        if current is None:
            if store.create_shipment(event.site, event.shipment_id, row):
                return "created"
            continue  # created by another copy meanwhile: read it and compare
        existing, etag = current
        unchanged = _compare(event, existing)
        if unchanged is not None:
            return unchanged
        if store.replace_shipment(event.site, event.shipment_id, row, etag):
            return "updated"
    raise WriteConflict(f"shipment {event.shipment_id} changed {MAX_WRITE_ATTEMPTS} times in a row")


def process(body: str, expected_site: str, store: Store) -> Result:
    """Record one queue message. Raises BadMessage (never retry-able) or WriteConflict."""
    event = parse(body, expected_site)
    duplicate = not store.add_event(event)
    return Result(event, duplicate, apply_to_shipment(store, event))
