"""The receiving dock: required on the receive page, shown on the shipment, and synced to Azure."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from conftest import SignedInClient
from larkspur_track.models import Location, OutboxEvent, Shipment
from larkspur_track.services import StepDetails

FORM = {
    "tracking_number": "LRK-DOCK-0001",
    "consignee": "Acme Retail (fictional)",
    "destination": "Raleigh NC",
}


def _location(session: Session, code: str) -> Location:
    return session.scalars(select(Location).where(Location.code == code)).one()


def _count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Shipment)) or 0


def test_the_receive_page_offers_the_dock_doors(client: SignedInClient) -> None:
    page = client.get("/shipments/new")

    assert '<select id="receiving_dock_id" name="receiving_dock_id" required>' in page.text
    for code in ("D1", "D2", "D3", "D4"):
        assert f">{code}</option>" in page.text


def test_receiving_needs_a_receiving_dock(client: SignedInClient, db_session: Session) -> None:
    response = client.post("/shipments", data={**FORM, "receiving_dock_id": ""})

    assert response.status_code == 422
    assert "Choose the receiving dock." in response.text
    assert _count(db_session) == 0


def test_a_bin_is_not_a_receiving_dock(
    client: SignedInClient, db_session: Session, step_details: StepDetails
) -> None:
    response = client.post(
        "/shipments", data={**FORM, "receiving_dock_id": str(step_details.bin_id)}
    )

    assert response.status_code == 422
    assert "Choose a dock door." in response.text
    assert _count(db_session) == 0


def test_the_receiving_dock_is_recorded_shown_and_synced(
    client: SignedInClient, db_session: Session
) -> None:
    door = _location(db_session, "D2")

    response = client.post("/shipments", data={**FORM, "receiving_dock_id": str(door.id)})
    page = client.get(response.headers["location"])

    assert response.status_code == 303
    shipment = db_session.scalars(select(Shipment)).one()
    assert shipment.receiving_dock_id == door.id
    assert "<dt>Received at dock</dt><dd>D2</dd>" in page.text
    assert "Receiving dock D2" in page.text
    row = db_session.scalars(select(OutboxEvent)).one()
    assert row.payload["shipment"]["receiving_dock"] == "D2"
    assert row.payload["detail"] == "Receiving dock D2"


def test_a_chosen_dock_is_kept_when_the_form_is_shown_again(
    client: SignedInClient, db_session: Session
) -> None:
    door = _location(db_session, "D3")

    response = client.post(
        "/shipments", data={**FORM, "tracking_number": "x", "receiving_dock_id": str(door.id)}
    )

    assert response.status_code == 422
    assert f'<option value="{door.id}" selected>D3</option>' in response.text
