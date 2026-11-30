"""Azure Table storage behind `core.Store`, signed in with the function app's managed identity.

Each site is one partition (`larkspur-dev`, `larkspur-prod`) and each row key is an ID, so a
repeat insert fails with 409 Conflict and a stale conditional update with 412 Precondition
Failed; both are answers here, not errors.
"""

import json
from datetime import UTC, datetime
from typing import Any

from azure.core import MatchConditions
from azure.core.credentials import TokenCredential
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.data.tables import TableServiceClient, UpdateMode

from larkspur_receiver.core import Event

EVENTS_TABLE = "shipmentevents"
SHIPMENTS_TABLE = "shipments"
CONFLICT = 409
PRECONDITION_FAILED = 412


def _without_empty(row: dict[str, Any]) -> dict[str, Any]:
    """Tables store no nulls: an unknown value is simply an absent property."""
    return {key: value for key, value in row.items() if value is not None}


def event_entity(event: Event) -> dict[str, Any]:
    return _without_empty(
        {
            "PartitionKey": event.site,
            "RowKey": event.event_id,
            "event_type": event.event_type,
            "occurred_at": event.occurred_at,
            "shipment_id": event.shipment_id,
            "tracking_number": event.shipment["tracking_number"],
            "from_status": event.from_status,
            "to_status": event.to_status,
            "actor": event.actor,
            "received_at": datetime.now(UTC),
            # The whole event as sent, for anything the columns above leave out.
            "payload": json.dumps(event.raw, separators=(",", ":"), sort_keys=True),
        }
    )


class TableStore:
    def __init__(self, endpoint: str, credential: TokenCredential) -> None:
        service = TableServiceClient(endpoint=endpoint, credential=credential)
        self._events = service.get_table_client(EVENTS_TABLE)
        self._shipments = service.get_table_client(SHIPMENTS_TABLE)

    def add_event(self, event: Event) -> bool:
        try:
            self._events.create_entity(event_entity(event))
        except HttpResponseError as error:
            if error.status_code == CONFLICT:
                return False
            raise
        return True

    def get_shipment(self, site: str, shipment_id: str) -> tuple[dict[str, Any], str] | None:
        try:
            entity = self._shipments.get_entity(partition_key=site, row_key=shipment_id)
        except ResourceNotFoundError:
            return None
        return dict(entity), entity.metadata["etag"]

    def create_shipment(self, site: str, shipment_id: str, row: dict[str, Any]) -> bool:
        entity = _without_empty({**row, "PartitionKey": site, "RowKey": shipment_id})
        try:
            self._shipments.create_entity(entity)
        except HttpResponseError as error:
            if error.status_code == CONFLICT:
                return False
            raise
        return True

    def replace_shipment(self, site: str, shipment_id: str, row: dict[str, Any], etag: str) -> bool:
        entity = _without_empty({**row, "PartitionKey": site, "RowKey": shipment_id})
        try:
            self._shipments.update_entity(
                entity,
                mode=UpdateMode.REPLACE,
                etag=etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except HttpResponseError as error:
            if error.status_code == PRECONDITION_FAILED:
                return False
            raise
        return True
