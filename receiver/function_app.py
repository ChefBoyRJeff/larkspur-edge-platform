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
from larkspur_receiver.health import STORAGE_SCOPE, check, summary
from larkspur_receiver.tables import TableStore

app = func.FunctionApp()
log = logging.getLogger("larkspur_receiver")
# The Azure SDK logs every HTTP request at INFO; keep only its warnings and errors, so the logs
# hold the receiver's own lines and stay well under the workspace's daily cap.
logging.getLogger("azure").setLevel(logging.WARNING)
_store: Store | None = None
_credential: DefaultAzureCredential | None = None
# NCRONTAB (with seconds): minute 7 of every hour.
POISON_CHECK_SCHEDULE = "0 7 * * * *"


def credential() -> DefaultAzureCredential:
    """The app's managed identity, created on first use."""
    global _credential
    if _credential is None:
        _credential = DefaultAzureCredential()
    return _credential


def store() -> Store:
    """One table client for the life of the worker process, created on first use."""
    global _store
    if _store is None:
        _store = TableStore(os.environ["EVENTS_TABLE_ENDPOINT"], credential())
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


@app.function_name("check_poison")
@app.timer_trigger(arg_name="timer", schedule=POISON_CHECK_SCHEDULE, run_on_startup=False)
def check_poison(timer: func.TimerRequest) -> None:
    """Hourly: count the poison queues and tell healthchecks.io (larkspur_receiver.health)."""
    ping_url = os.environ.get("POISON_CHECK_PING_URL", "")
    if not ping_url:
        log.warning("poison check skipped: POISON_CHECK_PING_URL is not set")
        return
    queues = [name for name in os.environ.get("POISON_QUEUES", "").split(",") if name]
    token = credential().get_token(STORAGE_SCOPE).token
    lengths = check(os.environ["EventsQueue__queueServiceUri"], queues, token, ping_url)
    if any(lengths.values()):
        log.warning("poison queues not empty: %s", summary(lengths))
    else:
        log.info("poison queues empty: %s", summary(lengths))
