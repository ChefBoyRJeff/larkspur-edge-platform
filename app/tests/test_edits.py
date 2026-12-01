"""Editing a shipment's consignee and destination, and the receive form's suggestions."""

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from conftest import MakeUser, SignedInClient
from larkspur_track.audit import AuditAction, recent_events
from larkspur_track.catalog import add_customer
from larkspur_track.models import EventKind, OutboxEvent, Shipment, ShipmentEvent, User
from larkspur_track.outbox import DETAILS_CHANGED
from larkspur_track.queries import activity_since, daily_flow, receive_suggestions
from larkspur_track.roles import UserRole
from larkspur_track.services import (
    NothingChangedError,
    ShipmentNotFoundError,
    StepDetails,
    advance_shipment,
    create_shipment,
    edit_shipment,
)
from larkspur_track.workflow import ShipmentStatus

SignInAs = Callable[[User], SignedInClient]
ZONE = "America/New_York"
FORM = {
    "tracking_number": "LRK-EDIT-0001",
    "consignee": "TarHeel River Pharmacy Supply (fictional)",
    "destination": "Dock 4, Charlotte NC",
}
EDIT = {
    "consignee": FORM["consignee"],
    "destination": "Charlotte NC",
    "reason": "Destination had the dock in it.",
}


def _new(session: Session, number: str = "LRK-EDIT-0001", **kwargs: object) -> Shipment:
    return create_shipment(
        session,
        tracking_number=number,
        consignee=FORM["consignee"],
        destination=FORM["destination"],
        **kwargs,
    )


def _outbox(session: Session) -> list[OutboxEvent]:
    return list(session.scalars(select(OutboxEvent).order_by(OutboxEvent.id)))


def _receive(client: SignedInClient) -> str:
    response = client.post("/shipments", data=FORM)
    assert response.status_code == 303
    return response.headers["location"]


@pytest.fixture
def clerk(make_user: MakeUser, sign_in_as: SignInAs) -> SignedInClient:
    return sign_in_as(make_user("cal.clerk", UserRole.CLERK))


@pytest.fixture
def admin(make_user: MakeUser, sign_in_as: SignInAs) -> SignedInClient:
    return sign_in_as(make_user("ada.admin", UserRole.ADMIN))


# The service


def test_an_edit_changes_the_details_and_adds_an_edit_event(
    db_session: Session, step_details: StepDetails
) -> None:
    shipment = _new(db_session)
    advance_shipment(db_session, shipment.id, ShipmentStatus.STORED, details=step_details)

    result = edit_shipment(
        db_session,
        shipment.id,
        consignee=FORM["consignee"],
        destination="Charlotte NC",
        reason="Destination had the dock in it.",
    )

    assert result.changed == ("destination",)
    assert shipment.destination == "Charlotte NC"
    assert shipment.status is ShipmentStatus.STORED
    event = result.event
    assert event.kind is EventKind.EDIT
    assert event.from_status is event.to_status is ShipmentStatus.STORED
    assert event.detail == "Destination: Dock 4, Charlotte NC → Charlotte NC"
    assert event.note == "Destination had the dock in it."
    assert [e.kind for e in shipment.events] == [EventKind.STATUS, EventKind.STATUS, EventKind.EDIT]


def test_an_edit_is_queued_for_azure_with_the_new_details(db_session: Session) -> None:
    shipment = _new(db_session)

    result = edit_shipment(
        db_session,
        shipment.id,
        consignee="Harbor Supply (fictional)",
        destination="Charlotte NC",
        reason="Wrong consignee and destination.",
    )

    row = _outbox(db_session)[-1]
    assert result.changed == ("consignee", "destination")
    assert row.event_id == result.event.id
    assert row.event_type == DETAILS_CHANGED
    assert row.payload["event_type"] == DETAILS_CHANGED
    assert row.payload["from_status"] == row.payload["to_status"] == "received"
    assert row.payload["shipment"]["consignee"] == "Harbor Supply (fictional)"
    assert row.payload["shipment"]["destination"] == "Charlotte NC"
    assert row.payload["note"] == "Wrong consignee and destination."


def test_an_edit_that_changes_nothing_is_refused_and_records_nothing(
    db_session: Session,
) -> None:
    shipment = _new(db_session)

    with pytest.raises(NothingChangedError):
        edit_shipment(
            db_session,
            shipment.id,
            consignee=FORM["consignee"],
            destination=FORM["destination"],
            reason="No change.",
        )

    assert len(shipment.events) == 1
    assert len(_outbox(db_session)) == 1


def test_editing_an_unknown_shipment_is_reported(db_session: Session) -> None:
    with pytest.raises(ShipmentNotFoundError):
        edit_shipment(db_session, uuid.UUID(int=0), consignee="A", destination="B", reason="C")


def test_a_timeline_row_written_without_a_kind_is_a_status_change(db_session: Session) -> None:
    """The release before edits doesn't know the kind column, and keeps serving during a rollout
    and after a rollback: its rows must still be status changes."""
    shipment = _new(db_session)
    event_id = uuid.uuid4()

    db_session.execute(
        text(
            "INSERT INTO shipment_events (id, shipment_id, from_status, to_status) "
            "VALUES (:id, :shipment_id, 'received', 'stored')"
        ),
        {"id": event_id, "shipment_id": shipment.id},
    )

    kind = db_session.scalar(select(ShipmentEvent.kind).where(ShipmentEvent.id == event_id))
    assert kind is EventKind.STATUS


def test_edits_do_not_count_on_the_dashboard(
    db_session: Session, step_details: StepDetails
) -> None:
    shipment = _new(db_session)
    for target in (ShipmentStatus.STORED, ShipmentStatus.PICKED, ShipmentStatus.SHIPPED):
        advance_shipment(db_session, shipment.id, target, details=step_details)
    edit_shipment(
        db_session,
        shipment.id,
        consignee=FORM["consignee"],
        destination="Charlotte NC",
        reason="Destination had the dock in it.",
    )
    # Every step and the edit at 10:00 AM EST on 11-20-2026.
    moment = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
    db_session.execute(
        update(ShipmentEvent)
        .where(ShipmentEvent.shipment_id == shipment.id)
        .values(occurred_at=moment)
    )
    db_session.flush()

    activity = activity_since(db_session, moment - timedelta(hours=1))
    flow = daily_flow(db_session, ZONE, date(2026, 11, 20))

    assert activity[ShipmentStatus.SHIPPED] == 1
    assert (flow[-1].received, flow[-1].shipped) == (1, 1)


# Suggestions


def test_suggestions_are_per_customer_most_recent_first_without_repeats(
    db_session: Session,
) -> None:
    north = add_customer(db_session, "North Goods (fictional)")
    south = add_customer(db_session, "South Goods (fictional)")
    start = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    rows = [
        ("LRK-SUG-1", north, "Alpha Co", "Charlotte NC"),
        ("LRK-SUG-2", north, "Beta Co", "Raleigh NC"),
        ("LRK-SUG-3", north, "Alpha Co", "Charlotte NC"),
        ("LRK-SUG-4", south, "Gamma Co", "Columbia SC"),
    ]
    for minutes, (number, customer, consignee, destination) in enumerate(rows):
        shipment = create_shipment(
            db_session,
            tracking_number=number,
            consignee=consignee,
            destination=destination,
            customer_id=customer.id,
        )
        shipment.created_at = start + timedelta(minutes=minutes)
    db_session.flush()

    suggestions = receive_suggestions(db_session)

    assert suggestions.consignees[str(north.id)] == ["Alpha Co", "Beta Co"]
    assert suggestions.destinations[str(north.id)] == ["Charlotte NC", "Raleigh NC"]
    assert suggestions.consignees[str(south.id)] == ["Gamma Co"]
    assert suggestions.all_consignees == ["Gamma Co", "Alpha Co", "Beta Co"]
    assert suggestions.all_destinations == ["Columbia SC", "Charlotte NC", "Raleigh NC"]


def test_the_receive_form_offers_previous_values(client: SignedInClient) -> None:
    _receive(client)

    page = client.get("/shipments/new")

    assert page.status_code == 200
    assert 'list="consignee-suggestions-all"' in page.text
    assert f'<option value="{FORM["consignee"]}">' in page.text
    assert '<option value="Dock 4, Charlotte NC">' in page.text
    assert "destination-suggestions-" in page.text


# The pages


def test_a_supervisor_edits_the_destination(client: SignedInClient, db_session: Session) -> None:
    location = _receive(client)
    assert "Edit details" in client.get(location).text
    form = client.get(f"{location}/edit")
    assert form.status_code == 200
    assert 'value="Dock 4, Charlotte NC"' in form.text

    response = client.post(f"{location}/edit", data=EDIT)
    page = client.get(location)

    assert response.status_code == 303
    assert response.headers["location"] == location
    assert "<dd>Charlotte NC</dd>" in page.text
    assert "details edited" in page.text
    assert "Destination: Dock 4, Charlotte NC → Charlotte NC" in page.text
    assert "Destination had the dock in it." in page.text
    [entry] = recent_events(db_session, action=AuditAction.SHIPMENT_EDITED)
    assert entry.detail == "LRK-EDIT-0001: changed destination"
    assert entry.actor_username == "sam.supervisor"


def test_an_admin_can_edit(admin: SignedInClient) -> None:
    location = _receive(admin)

    assert admin.get(f"{location}/edit").status_code == 200
    assert admin.post(f"{location}/edit", data=EDIT).status_code == 303


def test_a_clerk_cannot_edit(clerk: SignedInClient, db_session: Session) -> None:
    location = _receive(clerk)

    page = clerk.get(location)
    form = clerk.get(f"{location}/edit")
    response = clerk.post(f"{location}/edit", data=EDIT)

    assert "Edit details" not in page.text
    assert form.status_code == 403
    assert response.status_code == 403
    assert "needs the supervisor role" in response.text
    shipment = db_session.scalars(select(Shipment)).one()
    db_session.refresh(shipment)
    assert shipment.destination == FORM["destination"]
    assert (
        db_session.scalars(select(ShipmentEvent).where(ShipmentEvent.kind == EventKind.EDIT)).all()
        == []
    )


def test_a_reason_is_required(client: SignedInClient, db_session: Session) -> None:
    location = _receive(client)

    response = client.post(f"{location}/edit", data={**EDIT, "reason": "  "})

    assert response.status_code == 422
    assert "Enter why you are changing the details." in response.text
    shipment = db_session.scalars(select(Shipment)).one()
    db_session.refresh(shipment)
    assert shipment.destination == FORM["destination"]


def test_an_edit_without_changes_is_refused(client: SignedInClient) -> None:
    location = _receive(client)

    response = client.post(f"{location}/edit", data={**EDIT, "destination": FORM["destination"]})

    assert response.status_code == 422
    assert "Nothing changed" in response.text


def test_editing_an_unknown_shipment_returns_404(client: SignedInClient) -> None:
    missing = "/shipments/00000000-0000-4000-8000-000000000000"

    assert client.get(f"{missing}/edit").status_code == 404
    assert client.post(f"{missing}/edit", data=EDIT).status_code == 404
