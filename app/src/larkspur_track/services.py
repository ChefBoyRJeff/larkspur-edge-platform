"""Shipment operations: every status change goes through the workflow and adds a timeline event,
which is also queued in the outbox for Azure (larkspur_track.outbox). Edits of the consignee and
destination add a timeline event of their own, queued the same way.

Functions flush but never commit; the caller (a page or a job) owns the transaction.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from larkspur_track.catalog import unassigned_customer
from larkspur_track.models import (
    Carrier,
    Customer,
    EventKind,
    Location,
    LocationKind,
    Shipment,
    ShipmentEvent,
)
from larkspur_track.outbox import enqueue
from larkspur_track.workflow import ShipmentStatus, check_transition


class ShipmentNotFoundError(LookupError):
    """Raised when no shipment has the given id."""


class StepInputError(ValueError):
    """A step is missing what it must record (a customer, a bin, a dock door or a carrier).

    `field` names the form field the problem belongs to, when the page needs to know.
    """

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class NothingChangedError(ValueError):
    """An edit gave the same consignee and destination the shipment already has."""


@dataclass(frozen=True)
class EditResult:
    """The edit's timeline event, and which fields it changed ("consignee", "destination")."""

    event: ShipmentEvent
    changed: tuple[str, ...]


@dataclass(frozen=True)
class StepDetails:
    """What a step records: storing needs a bin; picking needs a dock door and a carrier."""

    bin_id: uuid.UUID | None = None
    dock_door_id: uuid.UUID | None = None
    carrier_id: uuid.UUID | None = None


def _location(
    session: Session, location_id: uuid.UUID | None, kind: LocationKind, field: str | None = None
) -> Location:
    location = None if location_id is None else session.get(Location, location_id)
    if location is None or location.kind is not kind or not location.is_active:
        message = "Choose a bin." if kind is LocationKind.BIN else "Choose a dock door."
        raise StepInputError(message, field)
    return location


def _carrier(session: Session, carrier_id: uuid.UUID | None) -> Carrier:
    carrier = None if carrier_id is None else session.get(Carrier, carrier_id)
    if carrier is None or not carrier.is_active:
        raise StepInputError("Choose a carrier.")
    return carrier


def _customer(session: Session, customer_id: uuid.UUID | None) -> Customer:
    if customer_id is None:
        return unassigned_customer(session)
    customer = session.get(Customer, customer_id)
    if customer is None or not customer.is_active:
        raise StepInputError("Choose a customer.", "customer_id")
    return customer


def create_shipment(
    session: Session,
    *,
    tracking_number: str,
    consignee: str,
    destination: str,
    note: str | None = None,
    actor_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    receiving_dock_id: uuid.UUID | None = None,
) -> Shipment:
    """Register a received shipment and record the first timeline event.

    Without a customer the shipment belongs to Unassigned; the receive page always sends one. The
    receive page also always sends the receiving dock (an active dock door); jobs such as the
    sample data may leave it out.
    """
    customer = _customer(session, customer_id)
    dock = None
    if receiving_dock_id is not None:
        dock = _location(session, receiving_dock_id, LocationKind.DOCK_DOOR, "receiving_dock_id")
    shipment = Shipment(
        tracking_number=tracking_number,
        consignee=consignee,
        destination=destination,
        status=ShipmentStatus.RECEIVED,
        customer=customer,
        receiving_dock=dock,
    )
    shipment.events.append(
        ShipmentEvent(
            kind=EventKind.STATUS,
            from_status=None,
            to_status=ShipmentStatus.RECEIVED,
            note=note,
            detail=None if dock is None else f"Receiving dock {dock.code}",
            actor_user_id=actor_id,
        )
    )
    session.add(shipment)
    session.flush()
    enqueue(session, shipment, shipment.events[0])
    return shipment


def advance_shipment(
    session: Session,
    shipment_id: uuid.UUID,
    target: ShipmentStatus,
    note: str | None = None,
    actor_id: uuid.UUID | None = None,
    details: StepDetails | None = None,
) -> ShipmentEvent:
    """Move a shipment to its next status. The row is locked so two clerks cannot both move it.

    Storing records a bin; picking records a dock door and a carrier (StepInputError if missing).
    """
    statement = (
        select(Shipment)
        .where(Shipment.id == shipment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    shipment = session.execute(statement).scalar_one_or_none()
    if shipment is None:
        raise ShipmentNotFoundError(str(shipment_id))
    check_transition(shipment.status, target)
    given = details or StepDetails()
    detail = None
    if target is ShipmentStatus.STORED:
        shipment.bin = _location(session, given.bin_id, LocationKind.BIN)
        detail = f"Bin {shipment.bin.code}"
    elif target is ShipmentStatus.PICKED:
        door = _location(session, given.dock_door_id, LocationKind.DOCK_DOOR)
        carrier = _carrier(session, given.carrier_id)
        shipment.dock_door, shipment.carrier = door, carrier
        detail = f"Dock door {door.code}, carrier {carrier.name}"
    event = ShipmentEvent(
        kind=EventKind.STATUS,
        from_status=shipment.status,
        to_status=target,
        note=note,
        detail=detail,
        actor_user_id=actor_id,
    )
    shipment.events.append(event)
    shipment.status = target
    session.flush()
    enqueue(session, shipment, event)
    return event


def edit_shipment(
    session: Session,
    shipment_id: uuid.UUID,
    *,
    consignee: str,
    destination: str,
    reason: str,
    actor_id: uuid.UUID | None = None,
) -> EditResult:
    """Correct a shipment's consignee and destination, at any status.

    The row is locked like a status change. The timeline event keeps the status (from and to are
    the same), records the old and new values and the reason, and is queued for Azure.
    """
    statement = (
        select(Shipment)
        .where(Shipment.id == shipment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    shipment = session.execute(statement).scalar_one_or_none()
    if shipment is None:
        raise ShipmentNotFoundError(str(shipment_id))
    changed: list[str] = []
    lines: list[str] = []
    if consignee != shipment.consignee:
        changed.append("consignee")
        lines.append(f"Consignee: {shipment.consignee} → {consignee}")
    if destination != shipment.destination:
        changed.append("destination")
        lines.append(f"Destination: {shipment.destination} → {destination}")
    if not changed:
        raise NothingChangedError("Nothing changed.")
    shipment.consignee, shipment.destination = consignee, destination
    event = ShipmentEvent(
        kind=EventKind.EDIT,
        from_status=shipment.status,
        to_status=shipment.status,
        note=reason,
        detail="; ".join(lines),
        actor_user_id=actor_id,
    )
    shipment.events.append(event)
    session.flush()
    enqueue(session, shipment, event)
    return EditResult(event, tuple(changed))
