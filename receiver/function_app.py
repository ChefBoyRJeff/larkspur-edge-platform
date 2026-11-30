"""Larkspur queue receiver: one queue-triggered function per environment (ADR-0014).

Each function reads its own environment's queue with the app's managed identity (connection
setting prefix `EventsQueue`) and records the event in Azure Table storage
(`EVENTS_TABLE_ENDPOINT`). A message that fails five times moves to `<queue>-poison`.
"""

import logging
import os

import azure.functions as func
from azure.identity import DefaultAzureCredential

from larkspur_receiver.core import BadMessage, Store, process
from larkspur_receiver.tables import TableStore

app = func.FunctionApp()
log = logging.getLogger("larkspur_receiver")
# The Azure SDK logs every HTTP request at INFO; keep only its warnings and errors, so the logs
# hold the receiver's own lines and stay well under the workspace's daily cap.
logging.getLogger("azure").setLevel(logging.WARNING)
_store: Store | None = None


def store() -> Store:
    """One table client for the life of the worker process, created on first use."""
    global _store
    if _store is None:
        _store = TableStore(os.environ["EVENTS_TABLE_ENDPOINT"], DefaultAzureCredential())
    return _store


def receive(msg: func.QueueMessage, site: str) -> None:
    try:
        body = msg.get_body().decode("utf-8")
        result = process(body, site, store())
    except (BadMessage, UnicodeDecodeError) as problem:
        # Logged with the queue message ID, never the body; the body stays in the poison queue.
        log.error("bad message %s on %s (try %s): %s", msg.id, site, msg.dequeue_count, problem)
        raise
    log.info(
        "event %s %s for shipment %s: %s, shipment %s",
        result.event.event_id,
        result.event.event_type,
        result.event.shipment_id,
        "duplicate" if result.duplicate else "stored",
        result.shipment,
    )


@app.function_name("receive_dev")
@app.queue_trigger(arg_name="msg", queue_name="larkspur-events-dev", connection="EventsQueue")
def receive_dev(msg: func.QueueMessage) -> None:
    receive(msg, "larkspur-dev")


@app.function_name("receive_prod")
@app.queue_trigger(arg_name="msg", queue_name="larkspur-events-prod", connection="EventsQueue")
def receive_prod(msg: func.QueueMessage) -> None:
    receive(msg, "larkspur-prod")
