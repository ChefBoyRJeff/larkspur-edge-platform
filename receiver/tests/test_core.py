"""The receiver's processing rules, against an in-memory store that behaves like Table storage.

Messages are built exactly as the site's sync worker builds them (larkspur_track.sync.envelope
around larkspur_track.outbox.event_payload).
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from larkspur_receiver.core import (
    BadMessage,
    Event,
    WriteConflict,
    apply_to_shipment,
    parse,
    process,
    shipment_row,
)

SITE = "larkspur-dev"
SHIPMENT_ID = "6f1c2c1e-0b7a-4b8e-9a43-0d0c5c3f6a11"
T0 = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)


class FakeTables:
    """Table storage semantics: unique keys, ETags that change on every write."""

    def __init__(self) -> None:
        self.events: dict[tuple[str, str], Event] = {}
        self.shipments: dict[tuple[str, str], tuple[dict[str, Any], str]] = {}
        self.writes = 0
        # Callbacks run just before a replace, to simulate another copy writing first.
        self.before_replace: list[Any] = []

    def _etag(self) -> str:
        self.writes += 1
        return f'W/"{self.writes}"'

    def add_event(self, event: Event) -> bool:
        key = (event.site, event.event_id)
        if key in self.events:
            return False
        self.events[key] = event
        return True

    def get_shipment(self, site: str, shipment_id: str) -> tuple[dict[str, Any], str] | None:
        return self.shipments.get((site, shipment_id))

    def create_shipment(self, site: str, shipment_id: str, row: dict[str, Any]) -> bool:
        key = (site, shipment_id)
        if key in self.shipments:
            return False
        self.shipments[key] = (dict(row), self._etag())
        return True

    def replace_shipment(self, site: str, shipment_id: str, row: dict[str, Any], etag: str) -> bool:
        if self.before_replace:
            self.before_replace.pop(0)(self)
        key = (site, shipment_id)
        if self.shipments[key][1] != etag:
            return False
        self.shipments[key] = (dict(row), self._etag())
        return True


def event_body(
    *,
    site: str = SITE,
    event_id: str | None = None,
    to_status: str = "received",
    from_status: str | None = None,
    at: datetime = T0,
    **changes: Any,
) -> dict[str, Any]:
    event = {
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": "shipment.received" if from_status is None else "shipment.status_changed",
        "occurred_at": at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "shipment": {
            "id": SHIPMENT_ID,
            "tracking_number": "LRK-1001",
            "consignee": "Harbor Supply",
            "destination": "Charlotte, NC",
            "customer": "Summit Labs",
            "bin": None,
            "dock_door": None,
            "carrier": None,
        },
        "from_status": from_status,
        "to_status": to_status,
        "note": None,
        "detail": None,
        "actor": "casey.holloway",
    }
    event.update(changes)
    return {"schema": 1, "site": site, "event": event}


def message(**kwargs: Any) -> str:
    return json.dumps(event_body(**kwargs))


def shipment(tables: FakeTables) -> dict[str, Any]:
    return tables.shipments[(SITE, SHIPMENT_ID)][0]


# Parsing


def test_a_sync_worker_message_parses() -> None:
    event = parse(message(to_status="stored", from_status="received"), SITE)
    assert event.event_type == "shipment.status_changed"
    assert event.occurred_at == T0
    assert event.shipment["tracking_number"] == "LRK-1001"
    assert event.shipment["bin"] is None
    assert event.actor == "casey.holloway"


def test_a_details_change_parses() -> None:
    body = message(
        event_type="shipment.details_changed",
        from_status="shipped",
        to_status="shipped",
        detail="Destination: Dock 4, Charlotte NC → Charlotte NC",
    )
    event = parse(body, SITE)
    assert event.event_type == "shipment.details_changed"
    assert event.from_status == event.to_status == "shipped"


def test_the_receiving_dock_is_kept_on_the_shipment() -> None:
    tables = FakeTables()
    body = event_body()
    body["event"]["shipment"]["receiving_dock"] = "D2"

    process(json.dumps(body), SITE, tables)

    assert shipment(tables)["receiving_dock"] == "D2"


def test_backfilled_events_without_the_later_fields_parse() -> None:
    body = event_body()
    for name in ("customer", "bin", "dock_door", "carrier"):
        del body["event"]["shipment"][name]
    del body["event"]["detail"]
    event = parse(json.dumps(body), SITE)
    assert event.shipment["customer"] is None
    assert event.shipment["receiving_dock"] is None


def test_event_and_shipment_ids_are_normalised() -> None:
    upper = str(uuid.uuid4()).upper()
    assert parse(message(event_id=upper), SITE).event_id == upper.lower()


def test_a_message_for_the_other_site_is_refused() -> None:
    with pytest.raises(BadMessage, match="larkspur-prod.*larkspur-dev"):
        parse(message(site="larkspur-prod"), SITE)


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("not json", "not JSON"),
        ("[]", "not a JSON object"),
        (json.dumps({**event_body(), "schema": 2}), "unknown schema 2"),
        (json.dumps({"schema": 1, "site": SITE}), "event is missing"),
        (message(event_id="nope"), "event_id is not a UUID"),
        (message(event_type="shipment.deleted"), "unknown event_type"),
        (message(occurred_at="yesterday"), "not an ISO 8601 time"),
        (message(occurred_at="2026-11-30T15:00:00"), "no time zone"),
        (message(to_status=""), "to_status is missing"),
        (message(from_status="received", event_type="shipment.received"), "does not match"),
        (message(event_type="shipment.details_changed"), "does not match"),
        (
            message(
                event_type="shipment.details_changed", from_status="stored", to_status="picked"
            ),
            "must keep the status",
        ),
        (message(shipment={"id": SHIPMENT_ID}), "tracking_number is missing"),
        (message(actor=7), "actor is not text"),
    ],
)
def test_malformed_messages_are_refused(body: str, problem: str) -> None:
    with pytest.raises(BadMessage, match=problem):
        parse(body, SITE)


# Exactly once per event_id


def test_a_new_event_is_stored_and_creates_the_shipment() -> None:
    tables = FakeTables()
    result = process(message(), SITE, tables)
    assert not result.duplicate
    assert result.shipment == "created"
    assert len(tables.events) == 1
    row = shipment(tables)
    assert row["status"] == "received"
    assert row["last_event_at"] == T0
    assert row["tracking_number"] == "LRK-1001"


def test_a_repeat_is_counted_once_and_changes_nothing() -> None:
    tables = FakeTables()
    body = message()
    process(body, SITE, tables)
    writes = tables.writes

    again = process(body, SITE, tables)

    assert again.duplicate
    assert again.shipment == "already-applied"
    assert len(tables.events) == 1
    assert tables.writes == writes


def test_the_same_event_id_from_each_site_is_kept_apart() -> None:
    tables = FakeTables()
    event_id = str(uuid.uuid4())
    process(message(event_id=event_id), SITE, tables)
    result = process(message(event_id=event_id, site="larkspur-prod"), "larkspur-prod", tables)
    assert not result.duplicate
    assert len(tables.events) == 2


def test_a_retry_finishes_a_shipment_update_that_failed_after_the_event_was_stored() -> None:
    tables = FakeTables()
    received = message()
    process(received, SITE, tables)
    stored = message(to_status="stored", from_status="received", at=T0 + timedelta(minutes=5))
    event = parse(stored, SITE)
    tables.add_event(event)  # the first try stored the event, then crashed

    retry = process(stored, SITE, tables)

    assert retry.duplicate
    assert retry.shipment == "updated"
    assert shipment(tables)["status"] == "stored"


# Order


def test_events_in_order_move_the_shipment_forward() -> None:
    tables = FakeTables()
    process(message(), SITE, tables)
    result = process(
        message(to_status="stored", from_status="received", at=T0 + timedelta(minutes=1)),
        SITE,
        tables,
    )
    assert result.shipment == "updated"
    assert shipment(tables)["status"] == "stored"


def test_a_details_change_updates_the_shipment_and_keeps_its_status() -> None:
    tables = FakeTables()
    process(message(), SITE, tables)
    body = event_body(
        event_type="shipment.details_changed",
        from_status="received",
        to_status="received",
        at=T0 + timedelta(minutes=1),
    )
    body["event"]["shipment"]["destination"] = "Greensboro, NC"

    result = process(json.dumps(body), SITE, tables)

    assert result.shipment == "updated"
    row = shipment(tables)
    assert row["destination"] == "Greensboro, NC"
    assert row["status"] == "received"
    assert row["last_event_type"] == "shipment.details_changed"


def test_an_older_event_arriving_late_does_not_go_backwards() -> None:
    tables = FakeTables()
    newer = message(to_status="picked", from_status="stored", at=T0 + timedelta(minutes=10))
    older = message(to_status="stored", from_status="received", at=T0 + timedelta(minutes=5))
    process(newer, SITE, tables)

    result = process(older, SITE, tables)

    assert not result.duplicate  # still recorded: the history is complete
    assert result.shipment == "older-ignored"
    assert shipment(tables)["status"] == "picked"
    assert len(tables.events) == 2


def test_an_older_event_first_creates_the_shipment_then_the_newer_one_wins() -> None:
    tables = FakeTables()
    process(message(to_status="stored", from_status="received", at=T0), SITE, tables)
    process(
        message(to_status="picked", from_status="stored", at=T0 + timedelta(seconds=1)),
        SITE,
        tables,
    )
    assert shipment(tables)["status"] == "picked"


def test_two_events_at_the_same_moment_are_ordered_by_event_id() -> None:
    low, high = sorted(str(uuid.uuid4()) for _ in range(2))
    tables = FakeTables()
    process(message(event_id=high, to_status="picked", from_status="stored"), SITE, tables)
    result = process(
        message(event_id=low, to_status="stored", from_status="received"), SITE, tables
    )
    assert result.shipment == "older-ignored"
    assert shipment(tables)["last_event_id"] == high


# Two copies writing at once


def test_a_concurrent_write_is_detected_and_the_newest_event_still_wins() -> None:
    tables = FakeTables()
    process(message(), SITE, tables)
    newest = parse(
        message(to_status="picked", from_status="stored", at=T0 + timedelta(minutes=9)), SITE
    )
    middle = message(to_status="stored", from_status="received", at=T0 + timedelta(minutes=4))

    def other_copy_writes_first(store: FakeTables) -> None:
        apply_to_shipment(store, newest)

    tables.before_replace.append(other_copy_writes_first)
    result = process(middle, SITE, tables)

    assert result.shipment == "older-ignored"  # re-read after the ETag changed
    assert shipment(tables)["status"] == "picked"


def test_a_shipment_created_by_another_copy_meanwhile_is_compared_not_overwritten() -> None:
    tables = FakeTables()
    newest = parse(
        message(to_status="picked", from_status="stored", at=T0 + timedelta(minutes=9)), SITE
    )
    real_create = tables.create_shipment

    def other_copy_creates_first(site: str, shipment_id: str, row: dict[str, Any]) -> bool:
        real_create(site, shipment_id, shipment_row(newest))
        return real_create(site, shipment_id, row)  # False: the row exists now

    tables.create_shipment = other_copy_creates_first  # type: ignore[method-assign]
    result = process(message(), SITE, tables)

    assert result.shipment == "older-ignored"
    assert shipment(tables)["status"] == "picked"


def test_endless_conflicts_give_up_so_the_queue_retries() -> None:
    tables = FakeTables()
    process(message(), SITE, tables)
    later = message(to_status="stored", from_status="received", at=T0 + timedelta(minutes=1))

    def bump(store: FakeTables) -> None:
        row, _ = store.shipments[(SITE, SHIPMENT_ID)]
        store.shipments[(SITE, SHIPMENT_ID)] = (row, store._etag())

    tables.before_replace.extend([bump] * 5)
    with pytest.raises(WriteConflict):
        process(later, SITE, tables)
