"""The hourly poison-queue check (ADR-0014): count the messages waiting in each poison queue and
tell healthchecks.io. Empty queues ping the check; any message, or a failed count, reports a
failure. healthchecks.io emails on a failure and also when the hourly pings stop.

Standard library only: the count is Get Queue Metadata's `x-ms-approximate-messages-count`
header, requested with the app's managed identity token (the poison queues' role includes
`queues/read`).
"""

from collections.abc import Callable, Iterable
from typing import Protocol, Self
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

STORAGE_SCOPE = "https://storage.azure.com/.default"
API_VERSION = "2021-12-02"
TIMEOUT_SECONDS = 10


class Response(Protocol):
    headers: dict[str, str]

    def __enter__(self) -> Self: ...
    def __exit__(self, *args: object) -> None: ...


Opener = Callable[..., Response]


def _https(url: str) -> str:
    if urlsplit(url).scheme != "https":
        raise ValueError("only https URLs are used")
    return url


def queue_length(service_uri: str, queue: str, token: str, open_url: Opener = urlopen) -> int:
    """Approximate number of messages in one queue (Get Queue Metadata)."""
    url = _https(f"{service_uri.rstrip('/')}/{queue}?comp=metadata")
    request = Request(  # noqa: S310 (https only, checked above)
        url,
        method="GET",
        headers={"Authorization": f"Bearer {token}", "x-ms-version": API_VERSION},
    )
    try:
        with open_url(request, timeout=TIMEOUT_SECONDS) as response:
            count = response.headers.get("x-ms-approximate-messages-count")
    except HTTPError as error:
        error.close()  # an HTTPError holds the response open; close it before raising
        raise
    if count is None:
        raise ValueError(f"{queue}: no message count in the response")
    return int(count)


def summary(lengths: dict[str, int]) -> str:
    return ", ".join(f"{queue} {count}" for queue, count in lengths.items())


def report(ping_url: str, lengths: dict[str, int], open_url: Opener = urlopen) -> bool:
    """Ping healthchecks.io: success if every queue is empty, else /fail. True if empty."""
    empty = all(count == 0 for count in lengths.values())
    send(ping_url, ok=empty, text=f"poison queues: {summary(lengths)}", open_url=open_url)
    return empty


def send(ping_url: str, ok: bool, text: str, open_url: Opener = urlopen) -> None:
    """One ping; the text shows in the check's log on healthchecks.io."""
    url = _https(ping_url.rstrip("/") + ("" if ok else "/fail"))
    request = Request(url, data=text.encode(), method="POST")  # noqa: S310 (https only)
    try:
        with open_url(request, timeout=TIMEOUT_SECONDS):
            pass
    except HTTPError as error:
        error.close()
        raise


def check(
    service_uri: str,
    queues: Iterable[str],
    token: str,
    ping_url: str,
    open_url: Opener = urlopen,
) -> dict[str, int]:
    """Count every queue and report. A count that fails is reported as a failure, then raised."""
    try:
        lengths = {queue: queue_length(service_uri, queue, token, open_url) for queue in queues}
    except Exception as error:
        send(
            ping_url,
            ok=False,
            text=f"poison check failed: {type(error).__name__}",
            open_url=open_url,
        )
        raise
    report(ping_url, lengths, open_url)
    return lengths
