"""The Azure-facing code: the Table storage adapter and the function definitions.

These need the Azure packages (installed by `uv sync`); the table service itself is replaced by
in-memory fakes that raise the same errors Table storage returns.
"""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

pytest.importorskip("azure.data.tables")
pytest.importorskip("azure.functions")

from azure.core.exceptions import (  # noqa: E402
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)

from larkspur_receiver.core import parse  # noqa: E402
from larkspur_receiver.tables import TableStore, event_entity  # noqa: E402
from tests.test_core import SHIPMENT_ID, SITE, message  # noqa: E402


class Row(dict[str, Any]):
    def __init__(self, data: dict[str, Any], etag: str) -> None:
        super().__init__(data)
        self.metadata = {"etag": etag}


def _error(kind: type[HttpResponseError], status: int) -> HttpResponseError:
    error = kind(message=f"HTTP {status}")
    error.status_code = status
    return error


class FakeTableClient:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Row] = {}
        self.version = 0

    def _key(self, entity: dict[str, Any]) -> tuple[str, str]:
        return entity["PartitionKey"], entity["RowKey"]

    def create_entity(self, entity: dict[str, Any]) -> None:
        if self._key(entity) in self.rows:
            raise _error(ResourceExistsError, 409)
        self.version += 1
        self.rows[self._key(entity)] = Row(entity, f'W/"{self.version}"')

    def get_entity(self, partition_key: str, row_key: str) -> Row:
        try:
            return self.rows[(partition_key, row_key)]
        except KeyError:
            raise _error(ResourceNotFoundError, 404) from None

    def update_entity(self, entity: dict[str, Any], **options: Any) -> None:
        current = self.rows[self._key(entity)]
        if options["etag"] != current.metadata["etag"]:
            raise _error(ResourceModifiedError, 412)
        self.version += 1
        self.rows[self._key(entity)] = Row(entity, f'W/"{self.version}"')


class NoCredential:
    def get_token(self, *scopes: str, **kwargs: Any) -> Any:
        raise AssertionError("no network in tests")


@pytest.fixture
def store() -> TableStore:
    tables = TableStore("https://example.table.core.windows.net", NoCredential())  # type: ignore[arg-type]
    tables._events = FakeTableClient()  # type: ignore[assignment]
    tables._shipments = FakeTableClient()  # type: ignore[assignment]
    return tables


def test_the_event_row_keeps_the_whole_event_and_drops_empty_values() -> None:
    event = parse(message(), SITE)
    row = event_entity(event)
    assert row["PartitionKey"] == SITE
    assert row["RowKey"] == event.event_id
    assert "from_status" not in row  # None: absent, as Table storage stores no nulls
    assert json.loads(row["payload"]) == event.raw
    assert row["occurred_at"] == datetime(2026, 11, 30, 15, 0, tzinfo=UTC)


def test_a_repeat_insert_is_reported_not_raised(store: TableStore) -> None:
    event = parse(message(), SITE)
    assert store.add_event(event) is True
    assert store.add_event(event) is False


def test_a_missing_shipment_reads_as_none(store: TableStore) -> None:
    assert store.get_shipment(SITE, SHIPMENT_ID) is None


def test_a_stale_etag_is_reported_not_raised(store: TableStore) -> None:
    assert store.create_shipment(SITE, SHIPMENT_ID, {"status": "received", "bin": None})
    assert store.create_shipment(SITE, SHIPMENT_ID, {"status": "received"}) is False
    row, etag = store.get_shipment(SITE, SHIPMENT_ID) or ({}, "")
    assert "bin" not in row
    assert store.replace_shipment(SITE, SHIPMENT_ID, {"status": "stored"}, etag)
    assert store.replace_shipment(SITE, SHIPMENT_ID, {"status": "picked"}, etag) is False
    assert (store.get_shipment(SITE, SHIPMENT_ID) or ({}, ""))[0]["status"] == "stored"


def test_other_errors_are_raised(store: TableStore) -> None:
    def refuse(entity: dict[str, Any]) -> None:
        raise _error(HttpResponseError, 403)

    store._events.create_entity = refuse  # type: ignore[method-assign]
    with pytest.raises(HttpResponseError):
        store.add_event(parse(message(), SITE))


@pytest.fixture(scope="module")
def functions() -> dict[str, Any]:
    """The app's functions, indexed once: like the Functions host, get_functions() may run only
    once per process (a second call reports every name as a duplicate)."""
    import function_app

    return {f.get_function_name(): f for f in function_app.app.get_functions()}


def test_one_function_per_environment_queue(functions: dict[str, Any]) -> None:
    assert set(functions) == {"receive_dev", "receive_prod", "check_poison"}
    for name, queue in (
        ("receive_dev", "larkspur-events-dev"),
        ("receive_prod", "larkspur-events-prod"),
    ):
        binding = functions[name].get_bindings_dict()["bindings"][0]
        assert binding["type"] == "queueTrigger"
        assert binding["queueName"] == queue
        assert binding["connection"] == "EventsQueue"


def test_the_azure_sdk_logs_only_warnings() -> None:
    import logging

    import function_app  # noqa: F401

    http_log = logging.getLogger("azure.core.pipeline.policies.http_logging_policy")
    assert http_log.getEffectiveLevel() == logging.WARNING


def test_the_poison_check_runs_hourly(functions: dict[str, Any]) -> None:
    binding = functions["check_poison"].get_bindings_dict()["bindings"][0]
    assert binding["type"] == "timerTrigger"
    assert binding["schedule"] == "0 7 * * * *"
